"""The stamp pass's key recovery (``docsgpt.parser.document_stamp.plan_stamp``): pure, no store or database."""

from __future__ import annotations

import pytest

from docsgpt.parser.document_stamp import plan_stamp
from docsgpt.storage.db.document_identity import (
    document_id,
    github_key,
    linear_key,
    reddit_key,
    s3_key,
    stamp_chunk_metadata,
    url_key,
)

SOURCE = "0b6c1f0e-5a51-4a3e-9d55-7f0f3c9a1a11"


def _chunk(cid, text="body", **metadata):
    return {"doc_id": cid, "text": text, "metadata": metadata}


def _only_update(plan):
    assert len(plan.updates) == 1
    return next(iter(plan.updates.values()))


@pytest.mark.unit
class TestUpload:
    def test_the_key_is_the_path_the_file_was_sent_under(self):
        manifest = {"files": {"Справка/guide.md": {"path": "f3a9/guide.md"}}}
        structure = {"f3a9/guide.md": {"type": "text/markdown", "size_bytes": 4, "sha256": "abc"}}
        plan = plan_stamp(
            SOURCE,
            {"type": "local", "sync_manifest": manifest},
            [
                _chunk("c1", "one", source="f3a9/guide.md", title="guide.md", chunk_index=0),
                _chunk("c2", "two", source="f3a9/guide.md", title="guide.md", chunk_index=1),
            ],
            structure_files=structure,
        )

        assert plan.origin == "upload"
        assert set(plan.updates) == {"c1", "c2"}
        meta = plan.updates["c1"]
        assert meta["doc_key"] == "Справка/guide.md"
        assert meta["doc_id"] == str(document_id(SOURCE, "Справка/guide.md"))
        assert (meta["path"], meta["filename"], meta["title"]) == ("Справка/guide.md", "guide.md", "guide.md")
        # The stored path and every other key stay.
        assert meta["source"] == "f3a9/guide.md" and meta["chunk_index"] == 0
        assert "url" not in meta
        [record] = plan.records
        assert (record.doc_key, record.path, record.content_hash) == ("Справка/guide.md", "Справка/guide.md", "abc")

    def test_a_parser_title_survives_and_a_stored_name_title_does_not(self):
        manifest = {"files": {"Report.pdf": {"path": "x1.pdf"}, "Notes.html": {"path": "x2.html"}}}
        plan = plan_stamp(
            SOURCE,
            {"type": "local", "sync_manifest": manifest},
            [_chunk("a", source="x1.pdf", title="x1.pdf"), _chunk("b", source="x2.html", title="Release notes")],
        )

        assert plan.updates["a"]["title"] == "Report.pdf"
        assert plan.updates["b"]["title"] == "Release notes"

    def test_without_a_manifest_the_stored_path_is_the_key(self):
        plan = plan_stamp(SOURCE, {"type": "local"}, [_chunk("a", source="docs/a.md")])

        assert _only_update(plan)["doc_key"] == "docs/a.md"

    def test_a_chunk_without_a_stored_path_stays_legacy(self):
        plan = plan_stamp(SOURCE, {"type": "local"}, [_chunk("a", title="orphan")])

        assert plan.updates == {} and plan.records == [] and plan.legacy == 1


@pytest.mark.unit
class TestStampedChunks:
    def test_chunks_with_identity_are_left_alone_and_keep_their_row(self):
        meta = stamp_chunk_metadata({"source": "a.md"}, SOURCE, "a.md", path="a.md", filename="a.md", title="A")
        plan = plan_stamp(SOURCE, {"type": "local"}, [_chunk("a", **meta), _chunk("b", source="b.md")])

        assert set(plan.updates) == {"b"}
        assert plan.stamped == 1
        assert {record.doc_key for record in plan.records} == {"a.md", "b.md"}

    def test_an_upload_stamped_before_keeps_its_stored_hash_in_its_row(self):
        """A visit after one whose row write failed: the chunks carry identity, the row still gets the file's hash."""
        manifest = {"files": {"Справка/guide.md": {"path": "f3a9/guide.md"}}}
        structure = {"f3a9/guide.md": {"type": "text/markdown", "size_bytes": 4, "sha256": "abc"}}
        meta = stamp_chunk_metadata(
            {"source": "f3a9/guide.md"}, SOURCE, "Справка/guide.md",
            path="Справка/guide.md", filename="guide.md", title="Guide",
        )

        plan = plan_stamp(
            SOURCE, {"type": "local", "sync_manifest": manifest}, [_chunk("a", **meta)], structure_files=structure,
        )

        assert plan.updates == {} and plan.stamped == 1
        [record] = plan.records
        assert (record.doc_key, record.title, record.content_hash) == ("Справка/guide.md", "Guide", "abc")

    def test_a_connector_file_stamped_before_keeps_its_listed_id_and_version_in_its_row(self):
        manifest = {"kind": "connector", "files": {"drive-1": {"path": "Team/plan.docx", "version": "v3"}}}
        meta = stamp_chunk_metadata(
            {"source": "Team/plan.docx"}, SOURCE, "drive-1", path="Team/plan.docx", filename="plan.docx", title="Plan",
        )

        plan = plan_stamp(
            SOURCE, {"type": "connector:file", "remote_data": {"provider": "google_drive"}}, [_chunk("a", **meta)],
            remote_files=manifest,
        )

        [record] = plan.records
        assert (record.upstream_id, record.version) == ("drive-1", "v3")

    def test_a_stamped_chunk_whose_key_another_rule_would_give_differently_keeps_its_own(self):
        """Its identity is never rewritten; facts recovered under another key are not borrowed."""
        manifest = {"files": {"renamed.md": {"path": "a.md"}}}
        structure = {"a.md": {"type": "text/markdown", "size_bytes": 4, "sha256": "abc"}}
        meta = stamp_chunk_metadata({"source": "a.md"}, SOURCE, "a.md", path="a.md", filename="a.md", title="A")

        plan = plan_stamp(
            SOURCE, {"type": "local", "sync_manifest": manifest}, [_chunk("a", **meta)], structure_files=structure,
        )

        assert plan.updates == {}
        [record] = plan.records
        assert (record.doc_key, record.content_hash) == ("a.md", None)

    def test_a_chunk_added_by_hand_is_left_alone(self):
        """D23: it keeps what the chunk API gave it, and makes no document of its own."""
        plan = plan_stamp(SOURCE, {"type": "local"}, [_chunk("a", source="a.md", chunk_origin="manual")])

        assert plan.updates == {} and plan.records == [] and plan.legacy == 0

    def test_a_blank_chunk_is_stamped_but_makes_no_row(self):
        plan = plan_stamp(SOURCE, {"type": "local"}, [_chunk("a", "   ", source="a.md")])

        assert set(plan.updates) == {"a"}
        assert plan.records == []


@pytest.mark.unit
class TestRemote:
    @pytest.mark.parametrize("kind", ["website", "url", "crawler", "sitemap"])
    def test_a_web_page_is_keyed_by_its_whole_address(self, kind):
        plan = plan_stamp(
            SOURCE,
            {"type": kind},
            [
                _chunk("a", source="https://A.example/docs/setup?b=2&a=1#x", file_path="docs/setup.md"),
                _chunk("b", source="https://b.example/docs/setup", file_path="docs/setup.md", title="Setup"),
            ],
        )

        a, b = plan.updates["a"], plan.updates["b"]
        assert a["doc_key"] == url_key("https://a.example/docs/setup?a=1&b=2")
        assert a["doc_key"] != b["doc_key"]
        assert (a["path"], a["filename"], a["title"]) == ("docs/setup.md", "setup.md", "setup.md")
        assert b["title"] == "Setup"
        assert a["url"] == "https://A.example/docs/setup?b=2&a=1#x"

    def test_github_file(self):
        plan = plan_stamp(
            SOURCE,
            {"type": "github"},
            [_chunk("a", source="https://github.com/Arc53/DocsGPT/blob/feature/x/docs/a.md", title="docs/a.md")],
        )

        meta = _only_update(plan)
        assert meta["doc_key"] == github_key("arc53", "docsgpt", "docs/a.md")
        assert (meta["path"], meta["filename"], meta["title"]) == ("docs/a.md", "a.md", "docs/a.md")

    def test_github_link_that_does_not_end_in_the_path_stays_legacy(self):
        plan = plan_stamp(
            SOURCE, {"type": "github"}, [_chunk("a", source="https://github.com/o/r/blob/main/b.md", title="a.md")],
        )

        assert plan.updates == {} and plan.legacy == 1

    def test_s3_object(self):
        plan = plan_stamp(
            SOURCE,
            {"type": "s3"},
            [
                _chunk("a", source="s3://bucket/reports/q1.txt", bucket="bucket", key="reports/q1.txt", title="q1.txt"),
                _chunk("b", source="s3://bucket/b.txt"),
            ],
        )

        assert plan.updates["a"]["doc_key"] == s3_key("bucket", "reports/q1.txt")
        assert plan.updates["a"]["path"] == "reports/q1.txt"
        assert plan.updates["b"]["doc_key"] == "s3://bucket/b.txt"

    def test_s3_objects_named_apart_by_a_leading_slash_or_space_stay_two_documents(self):
        """The key after the bucket's ``/`` is the object's own, from its fields or its address."""
        plan = plan_stamp(
            SOURCE,
            {"type": "s3"},
            [
                _chunk("a", source="s3://bucket/a.txt"),
                _chunk("b", source="s3://bucket//a.txt"),
                _chunk("c", source="s3://bucket/ a.txt"),
                _chunk("d", source="s3://bucket/q?x#y.txt"),
                _chunk("e", bucket="bucket", key="/a.txt", source="s3://bucket//a.txt"),
            ],
        )

        keys = {chunk: plan.updates[chunk]["doc_key"] for chunk in "abcde"}
        assert keys == {
            "a": s3_key("bucket", "a.txt"), "b": s3_key("bucket", "/a.txt"), "c": s3_key("bucket", " a.txt"),
            "d": s3_key("bucket", "q?x#y.txt"), "e": s3_key("bucket", "/a.txt"),
        }
        assert plan.updates["b"]["path"] == "/a.txt"

    def test_github_files_named_apart_by_a_space_stay_two_documents(self):
        """A git name's leading space is its own."""
        plan = plan_stamp(
            SOURCE,
            {"type": "github"},
            [
                _chunk("a", source="https://github.com/o/r/blob/main/notes.md", file_path="notes.md"),
                _chunk("b", source="https://github.com/o/r/blob/main/ notes.md", file_path=" notes.md"),
            ],
        )

        assert plan.updates["a"]["doc_key"] == github_key("o", "r", "notes.md")
        assert plan.updates["b"]["doc_key"] == github_key("o", "r", " notes.md")
        assert plan.updates["b"]["filename"] == " notes.md"

    def test_reddit_posts_with_one_title_stay_two_documents(self):
        plan = plan_stamp(
            SOURCE,
            {"type": "reddit"},
            [
                _chunk("a", post_id="abc", title="Same", source="https://reddit.com/r/x/1"),
                _chunk("b", post_id="t3_def", title="Same", source="https://reddit.com/r/x/2"),
            ],
        )

        assert plan.updates["a"]["doc_key"] == reddit_key("abc")
        assert plan.updates["b"]["doc_key"] == reddit_key("def")
        assert {record.upstream_id for record in plan.records} == {"abc", "t3_def"}

    def test_linear_issue_and_document(self):
        plan = plan_stamp(
            SOURCE,
            {"type": "linear"},
            [
                _chunk("i", linear_id="1", source="https://linear.app/acme/issue/ENG-1/x", file_path="ENG/ENG-1.md"),
                _chunk("d", linear_id="2", source="https://linear.app/acme/document/y", file_path="P/Documents/Y.md"),
                _chunk("i2", linear_id="3", source="", file_path="ENG/ENG-3.md"),
                _chunk("d2", linear_id="4", source="", file_path="P/Documents/Z.md"),
            ],
        )

        assert plan.updates["i"]["doc_key"] == linear_key("issue", "1")
        assert plan.updates["d"]["doc_key"] == linear_key("doc", "2")
        assert plan.updates["i2"]["doc_key"] == linear_key("issue", "3")
        assert plan.updates["d2"]["doc_key"] == linear_key("doc", "4")


@pytest.mark.unit
class TestConnector:
    MANIFEST = {
        "format": 1,
        "kind": "connector",
        "settings": "k",
        "files": {
            "drive-1": {"path": "Team/plan.docx", "version": "v1", "url": "https://drive/1", "tokens": 3},
            "drive-2": {"path": "Team/notes.txt", "version": None, "pending_paths": ["Team/notes.txt"]},
        },
    }

    def test_the_key_is_the_provider_id(self):
        plan = plan_stamp(
            SOURCE,
            {"type": "connector:file", "remote_data": {"provider": "google_drive"}},
            [
                _chunk("a", source="Team/plan.docx", title="plan.docx"),
                # A pending record's chunks may be at another path: legacy until the next sync.
                _chunk("b", source="Team/notes.txt"),
                _chunk("c", source="Team/gone.txt"),
            ],
            remote_files=self.MANIFEST,
        )

        assert plan.origin == "google_drive"
        meta = _only_update(plan)
        assert meta["doc_key"] == "drive-1"
        assert (meta["path"], meta["filename"], meta["url"]) == ("Team/plan.docx", "plan.docx", "https://drive/1")
        [record] = plan.records
        assert (record.upstream_id, record.version) == ("drive-1", "v1")
        assert plan.legacy == 2

    def test_a_confluence_file_takes_the_key_its_manifest_record_keeps(self):
        files = {
            "page:1": {"path": "Intro.html", "version": "3", "key": "cloud:77:1", "url": "https://acme/p/1"},
            "attachment:a1": {"path": "spec.pdf", "version": "1", "key": "cloud:77:1/a1"},
        }
        plan = plan_stamp(
            SOURCE,
            {"type": "connector:file", "remote_data": {"provider": "confluence"}},
            [_chunk("a", source="Intro.html", title="Intro.html"), _chunk("b", source="spec.pdf")],
            remote_files={**self.MANIFEST, "files": files},
        )

        assert plan.origin == "confluence"
        assert {cid: meta["doc_key"] for cid, meta in plan.updates.items()} == {"a": "cloud:77:1", "b": "cloud:77:1/a1"}
        assert plan.updates["a"]["doc_id"] == str(document_id(SOURCE, "cloud:77:1"))
        assert sorted((r.doc_key, r.upstream_id, r.url) for r in plan.records) == [
            ("cloud:77:1", "page:1", "https://acme/p/1"), ("cloud:77:1/a1", "attachment:a1", None),
        ]

    def test_a_confluence_record_from_before_keys_were_kept_stays_legacy(self):
        plan = plan_stamp(
            SOURCE,
            {"type": "connector:file", "remote_data": {"provider": "confluence"}},
            [_chunk("a", source="Page.html")],
            remote_files={**self.MANIFEST, "files": {"page:1": {"path": "Page.html", "version": "1"}}},
        )

        assert plan.origin == "confluence" and plan.updates == {} and plan.legacy == 1

    def test_a_drive_record_with_a_key_of_its_own_keeps_it(self):
        files = {"drive-1": {"path": "Team/plan.docx", "version": "v1", "key": "drive-1"}}
        plan = plan_stamp(
            SOURCE,
            {"type": "connector:file", "remote_data": {"provider": "share_point"}},
            [_chunk("a", source="Team/plan.docx")],
            remote_files={**self.MANIFEST, "files": files},
        )

        assert _only_update(plan)["doc_key"] == "drive-1"

    def test_the_rules_version_moved_on_when_confluence_became_recoverable(self):
        from docsgpt.parser.document_stamp import STAMP_VERSION

        assert STAMP_VERSION >= 2

    def test_unknown_types_are_not_stamped(self):
        plan = plan_stamp(SOURCE, {"type": "something"}, [_chunk("a", source="a.md", page_id=SOURCE)])
        assert plan.origin is None and plan.updates == {}


PAGE = "5f1d2c3b-4a59-4e6f-8a7b-9c0d1e2f3a4b"


@pytest.mark.unit
class TestWiki:
    def test_a_page_chunk_is_keyed_by_its_page_id(self):
        plan = plan_stamp(SOURCE, {"type": "wiki"}, [
            _chunk("c1", source="docs/a.md", file_path="docs/a.md", filename="docs/a.md", title="Alpha",
                   page_id=PAGE, version=3, content_hash="h3"),
            # Embedded before the tree path form: the leading slash goes.
            _chunk("c2", source="/docs/a.md", title="Alpha", page_id=PAGE, version=3, content_hash="h3"),
        ])
        assert plan.origin == "wiki"
        meta = plan.updates["c1"]
        assert (meta["doc_key"], meta["doc_id"]) == (PAGE, str(document_id(SOURCE, PAGE)))
        assert (meta["path"], meta["filename"], meta["title"]) == ("docs/a.md", "a.md", "Alpha")
        assert plan.updates["c2"]["path"] == "docs/a.md"
        [record] = plan.records
        assert (record.doc_key, record.path, record.version, record.content_hash) == (PAGE, "docs/a.md", "3", "h3")

    def test_an_untitled_pages_title_is_its_file_name(self):
        # Untitled pages were titled by their tree path.
        plan = plan_stamp(SOURCE, {"type": "wiki"}, [_chunk("c1", source="docs/a.md", title="docs/a.md", page_id=PAGE)])
        assert _only_update(plan)["title"] == "a.md"

    def test_a_chunk_without_a_page_stays_legacy(self):
        plan = plan_stamp(SOURCE, {"type": "wiki", "config": {"kind": "wiki"}}, [
            _chunk("c1", source="a.md"), _chunk("c2", source="b.md", page_id="not-a-uuid"),
        ])
        assert plan.updates == {} and plan.legacy == 2

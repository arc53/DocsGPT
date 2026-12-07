"""The document-identity contract: derived ids, a key per origin, the fields every chunk carries."""

import datetime
import uuid
from types import SimpleNamespace

import pytest

from docsgpt.storage.db import document_identity as ident

SOURCE = "6a1f2c3e-0b4d-4e5f-8a9b-0c1d2e3f4a5b"


@pytest.mark.unit
class TestDocumentId:
    def test_the_id_is_uuid5_of_the_source_and_the_key(self):
        expected = uuid.uuid5(ident.DOCUMENT_ID_NAMESPACE, f"{SOURCE}:guide/intro.md")
        assert ident.document_id(SOURCE, "guide/intro.md") == expected

    def test_the_namespace_is_pinned(self):
        assert ident.DOCUMENT_ID_NAMESPACE == uuid.UUID("9f574fc1-b76c-451b-9e1c-7e4d82a113fa")

    def test_the_same_key_in_another_source_is_another_document(self):
        other = "0b8e7d6c-5a4f-4e3d-9c2b-1a0f9e8d7c6b"
        assert ident.document_id(SOURCE, "a.md") != ident.document_id(other, "a.md")

    def test_a_source_id_in_any_spelling_derives_the_same_id(self):
        assert ident.document_id(SOURCE.upper(), "a.md") == ident.document_id(uuid.UUID(SOURCE), "a.md")

    @pytest.mark.parametrize("source, key", [("not-a-uuid", "a.md"), (SOURCE, ""), (SOURCE, None)])
    def test_a_bad_source_or_an_empty_key_is_refused(self, source, key):
        with pytest.raises(ValueError):
            ident.document_id(source, key)


@pytest.mark.unit
class TestUploadKey:
    @pytest.mark.parametrize("path, key", [
        ("guide/intro.md", "guide/intro.md"),
        ("/guide//./intro.md", "guide/intro.md"),
        ("guide\\intro.md", "guide/intro.md"),
        ("../../etc/passwd", "etc/passwd"),
        # One file whatever the client's Unicode form: macOS sends names decomposed.
        ("résumé.pdf", "résumé.pdf"),
        ("введение/глава.md", "введение/глава.md"),
    ])
    def test_the_original_relative_path_in_one_spelling(self, path, key):
        assert ident.upload_key(path) == key

    @pytest.mark.parametrize("path", ["", "/", "./..", None])
    def test_no_path_is_refused(self, path):
        with pytest.raises(ValueError):
            ident.upload_key(path)


@pytest.mark.unit
class TestUrlKey:
    @pytest.mark.parametrize("url, key", [
        ("https://Docs.Example.com/setup", "https://docs.example.com/setup"),
        ("HTTPS://docs.example.com/setup#install", "https://docs.example.com/setup"),
        ("https://docs.example.com", "https://docs.example.com/"),
        ("https://docs.example.com:443/a", "https://docs.example.com/a"),
        ("https://docs.example.com:8443/a", "https://docs.example.com:8443/a"),
        ("https://docs.example.com/a?b=2&a=1&a=0", "https://docs.example.com/a?a=0&a=1&b=2"),
        ("https://docs.example.com/a?", "https://docs.example.com/a"),
        ("https://docs.example.com/caf%c3%a9", "https://docs.example.com/caf%C3%A9"),
        ("https://docs.example.com/café", "https://docs.example.com/caf%C3%A9"),
        ("https://docs.example.com/x/../a/./b", "https://docs.example.com/a/b"),
        ("https://bücher.de/a", "https://xn--bcher-kva.de/a"),
        # Credentials never become part of a key, nor of anything shown.
        ("https://user:secret@docs.example.com/a", "https://docs.example.com/a"),
        # The trailing slash is the path's: kept.
        ("https://docs.example.com/a/", "https://docs.example.com/a/"),
    ])
    def test_scheme_host_path_and_sorted_query_fragment_dropped(self, url, key):
        assert ident.url_key(url) == key

    def test_two_hosts_with_one_path_are_two_documents(self):
        assert ident.url_key("https://a.example/docs/setup") != ident.url_key("https://b.example/docs/setup")

    def test_the_scheme_counts(self):
        assert ident.url_key("http://x.io/a") != ident.url_key("https://x.io/a")

    @pytest.mark.parametrize("url", ["", "docs/setup", "https://", "mailto:a@b.c", None])
    def test_an_address_without_a_host_is_refused(self, url):
        with pytest.raises(ValueError):
            ident.url_key(url)


@pytest.mark.unit
class TestOriginKeys:
    def test_github(self):
        assert ident.github_key("Arc53", "DocsGPT", "/docs/README.md") == "arc53/docsgpt:docs/README.md"

    def test_s3(self):
        assert ident.s3_key("my-bucket", "reports/2026/q1.pdf") == "s3://my-bucket/reports/2026/q1.pdf"
        # A key is the object's name: case, inner and leading slashes and spaces are its own.
        assert ident.s3_key("b", "A//b.txt") == "s3://b/A//b.txt"
        assert ident.s3_key("b", "/reports/q1.pdf") == "s3://b//reports/q1.pdf"

    @pytest.mark.parametrize("post_id", ["1abcde", "t3_1abcde", " 1ABCDE "])
    def test_reddit(self, post_id):
        assert ident.reddit_key(post_id) == "reddit:1abcde"

    def test_linear(self):
        assert ident.linear_key("issue", "a1b2") == "linear:issue:a1b2"
        assert ident.linear_key("doc", "d9") == "linear:doc:d9"
        with pytest.raises(ValueError):
            ident.linear_key("project", "p1")

    def test_provider_item(self):
        assert ident.provider_item_key(" 1AbC-drive-id ") == "1AbC-drive-id"

    def test_confluence(self):
        assert ident.confluence_key("cloud-1", "ENG", "12345") == "cloud-1:ENG:12345"
        assert ident.confluence_key("cloud-1", "ENG", "12345", "att678") == "cloud-1:ENG:12345/att678"

    def test_wiki_page(self):
        page = "D3B07384-D113-4EC6-A3F5-4F4A0E0C2E5F"
        assert ident.wiki_page_key(page) == page.lower()
        with pytest.raises(ValueError):
            ident.wiki_page_key("intro.md")

    @pytest.mark.parametrize("call", [
        lambda: ident.github_key("", "r", "p"),
        lambda: ident.github_key("o", "r", "/"),
        lambda: ident.s3_key("", "k"),
        lambda: ident.s3_key("b", ""),
        lambda: ident.reddit_key("t3_"),
        lambda: ident.linear_key("issue", ""),
        lambda: ident.provider_item_key("  "),
        lambda: ident.confluence_key("c", "", "1"),
        lambda: ident.confluence_key("c", "S", "1", " "),
    ])
    def test_an_empty_part_is_refused(self, call):
        with pytest.raises(ValueError):
            call()


@pytest.mark.unit
class TestChunkFields:
    def test_a_chunk_gets_one_meaning_per_field_and_keeps_source(self):
        meta = {"source": "guide/6a0f.md", "title": "Intro", "token_count": 4}
        out = ident.stamp_chunk_metadata(
            meta, SOURCE, "guide/введение.md", path="guide/введение.md", filename="введение.md", title="Intro",
        )
        assert out is meta
        assert meta == {
            "source": "guide/6a0f.md",
            "token_count": 4,
            "doc_id": str(ident.document_id(SOURCE, "guide/введение.md")),
            "doc_key": "guide/введение.md",
            "path": "guide/введение.md",
            "filename": "введение.md",
            "title": "Intro",
        }

    def test_a_url_is_stamped_only_when_there_is_one(self):
        meta = ident.stamp_chunk_metadata({}, SOURCE, "k", path="k", filename="k", title="t", url="https://x.io/k")
        assert meta["url"] == "https://x.io/k"
        assert "url" not in ident.stamp_chunk_metadata({}, SOURCE, "k", path="k", filename="k", title="t")

    def test_the_field_list(self):
        assert ident.CHUNK_FIELDS == ("doc_id", "doc_key", "path", "filename", "title", "url")


def _chunk(text, **meta):
    return SimpleNamespace(page_content=text, metadata=meta)


@pytest.mark.unit
class TestRecordsFromChunks:
    def test_one_record_per_document_from_its_first_chunk(self):
        a = ident.stamp_chunk_metadata({}, SOURCE, "a.md", path="a.md", filename="a.md", title="A")
        b = ident.stamp_chunk_metadata({}, SOURCE, "b/b.md", path="b/b.md", filename="b.md", title="B")
        records = ident.records_from_chunks(
            [_chunk("one", **a), _chunk("two", **a), _chunk("three", **b)],
            content_hashes={"a.md": "h-a"},
        )
        assert [r.doc_key for r in records] == ["a.md", "b/b.md"]
        assert records[0] == ident.DocumentRecord(
            doc_key="a.md", path="a.md", filename="a.md", title="A", content_hash="h-a",
        )
        assert records[1].content_hash is None

    def test_a_chunk_without_identity_or_text_makes_no_record(self):
        a = ident.stamp_chunk_metadata({}, SOURCE, "a.md", path="a.md", filename="a.md", title="A")
        assert ident.records_from_chunks([_chunk("x", source="legacy.md"), _chunk("  ", **a)]) == []

    def test_dict_chunks_are_read_too(self):
        a = ident.stamp_chunk_metadata({}, SOURCE, "a.md", path="a.md", filename="a.md", title="A")
        assert [r.doc_key for r in ident.records_from_chunks([{"text": "x", "metadata": a}])] == ["a.md"]


@pytest.mark.unit
class TestLegacyChunkCount:
    """How many chunks of an index written whole carry no document identity (its stamp mark's ``legacy``)."""

    def test_chunks_without_identity_are_counted_and_hand_added_or_empty_ones_are_not(self):
        a = ident.stamp_chunk_metadata({}, SOURCE, "a.md", path="a.md", filename="a.md", title="A")
        manual = {ident.CHUNK_ORIGIN_FIELD: ident.MANUAL_ORIGIN}
        chunks = [
            _chunk("stamped", **a),
            _chunk("carried from the old index", source="old.md"),
            {"text": "no key", "metadata": {"doc_id": a["doc_id"]}},
            _chunk("added by hand", **manual),
            _chunk("  ", source="dropped.md"),
        ]
        assert ident.legacy_chunk_count(chunks) == 2

    def test_an_index_of_stamped_chunks_has_none(self):
        a = ident.stamp_chunk_metadata({}, SOURCE, "a.md", path="a.md", filename="a.md", title="A")
        assert ident.legacy_chunk_count([_chunk("one", **a), {"text": "two", "metadata": a}]) == 0
        assert ident.legacy_chunk_count([]) == 0


@pytest.mark.unit
class TestDocumentFacts:
    """M04: a loader's upstream facts, one shape, on the chunks and on the row."""

    def test_the_facts_are_chunk_keys_named_as_the_row_fields(self):
        facts = ident.document_facts(
            upstream_id="item-1", media_type="Application/PDF; charset=binary", version="v3",
            origin_created_at="2024-01-02T03:04:05.120Z", origin_modified_at=1704164645,
            author=" Ada ", origin={"state": "Done", "labels": ["b", "a"], "empty": "", "none": None},
        )
        assert facts == {
            "upstream_id": "item-1",
            "media_type": "application/pdf",
            "version": "v3",
            "origin_created_at": "2024-01-02T03:04:05.120000+00:00",
            "origin_modified_at": "2024-01-02T03:04:05+00:00",
            "author": "Ada",
            "origin": {"state": "Done", "labels": ["b", "a"]},
        }
        assert set(ident.FACT_FIELDS) | {ident.ORIGIN_FIELD} == set(facts)

    def test_unknown_facts_are_left_out(self):
        assert ident.document_facts(version="", author=None, origin_created_at="not a date", origin={}) == {}

    @pytest.mark.parametrize("value", [
        "Tue, 02 Jan 2024 03:04:05 GMT",
        "2024-01-02T03:04:05Z",
        "2024-01-02T04:04:05+01:00",
        1704164645.0,
    ])
    def test_upstream_dates_in_any_spelling_read_as_one_utc_time(self, value):
        assert ident.document_facts(origin_modified_at=value) == {"origin_modified_at": "2024-01-02T03:04:05+00:00"}

    def test_a_date_without_a_zone_is_utc(self):
        assert ident.document_facts(origin_created_at="2024-01-02") == {
            "origin_created_at": "2024-01-02T00:00:00+00:00",
        }

    def test_nul_characters_are_dropped(self):
        assert ident.document_facts(author="A\x00da", origin={"x": "y\x00"}) == {"author": "Ada", "origin": {"x": "y"}}

    def test_a_boolean_or_an_out_of_range_number_is_no_date(self):
        assert ident.document_facts(origin_modified_at=True, origin_created_at=10 ** 20) == {}

    @pytest.mark.parametrize("value", [
        # .NET's DateTime.MinValue with a positive offset, and its far end with a negative one:
        # both parse, but neither has a UTC time a datetime can hold.
        "0001-01-01T00:00:00+01:00",
        "9999-12-31T23:30:00-05:00",
        datetime.datetime(1, 1, 1, tzinfo=datetime.timezone(datetime.timedelta(hours=1))),
    ])
    def test_a_date_out_of_range_in_utc_is_no_date(self, value):
        assert ident.upstream_time(value) is None
        assert ident.document_facts(origin_modified_at=value) == {}

    def test_a_record_takes_the_facts_from_its_first_chunk(self):
        meta = ident.stamp_chunk_metadata({}, SOURCE, "a.md", path="a.md", filename="a.md", title="A")
        meta.update(ident.document_facts(
            upstream_id="7", media_type="text/markdown", version="sha", origin_created_at="2024-01-02T03:04:05Z",
            origin_modified_at="2024-02-02T03:04:05Z", author="Ada", origin={"state": "Done"},
        ))
        (record,) = ident.records_from_chunks([_chunk("one", **meta)])
        assert (record.upstream_id, record.media_type, record.version, record.author) == (
            "7", "text/markdown", "sha", "Ada",
        )
        assert record.origin_created_at.isoformat() == "2024-01-02T03:04:05+00:00"
        assert record.origin_modified_at.isoformat() == "2024-02-02T03:04:05+00:00"

    def test_a_record_reads_no_fact_from_a_chunk_without_any(self):
        meta = ident.stamp_chunk_metadata({}, SOURCE, "a.md", path="a.md", filename="a.md", title="A")
        (record,) = ident.records_from_chunks([_chunk("one", **meta, author=["not", "text"], version=3)])
        assert (record.upstream_id, record.version, record.author, record.origin_created_at) == (None, "3", None, None)

    def test_upstream_facts_win_and_document_properties_fill_the_rest(self):
        """A loader's facts win; a file's own properties (Office, EPUB) fill only what upstream left empty."""
        meta = ident.stamp_chunk_metadata({}, SOURCE, "a.docx", path="a.docx", filename="a.docx", title="A")
        meta.update(ident.document_facts(author="Drive owner", origin_modified_at="2024-03-01T00:00:00Z"))
        chunk = _chunk("one", **meta)
        chunk.parse = {"engine": "x", "properties": {
            "author": "Word author", "created": "2020-01-01T00:00:00+00:00", "modified": "2020-02-01T00:00:00+00:00",
        }}
        (record,) = ident.records_from_chunks([chunk])
        assert record.author == "Drive owner"
        assert record.origin_modified_at.isoformat() == "2024-03-01T00:00:00+00:00"
        assert record.origin_created_at.isoformat() == "2020-01-01T00:00:00+00:00"


@pytest.mark.unit
class TestManualChunksAndStaleness:
    """D23 and D1 (M06b): a chunk added by hand, and a document whose fetch kept failing."""

    def test_a_chunk_is_manual_only_when_marked(self):
        from docsgpt.storage.db.document_identity import CHUNK_ORIGIN_FIELD, MANUAL_ORIGIN, is_manual_chunk

        assert is_manual_chunk({CHUNK_ORIGIN_FIELD: MANUAL_ORIGIN})
        assert not is_manual_chunk({"origin": {"size": 3}})
        assert not is_manual_chunk({})
        assert not is_manual_chunk(None)

    def test_a_document_is_stale_after_five_failed_syncs_in_a_row(self):
        from docsgpt.storage.db.document_identity import STALE_AFTER_FAILURES, is_stale

        assert STALE_AFTER_FAILURES == 5
        assert [is_stale(n) for n in (0, 4, 5, 9)] == [False, False, True, True]
        assert not is_stale(None)

    def test_a_manual_chunk_makes_no_row(self):
        from docsgpt.storage.db.document_identity import CHUNK_ORIGIN_FIELD, MANUAL_ORIGIN

        meta = ident.stamp_chunk_metadata({}, SOURCE, "a.md", path="a.md", filename="a.md", title="Mine")
        assert ident.records_from_chunks([{"text": "x", "metadata": {**meta, CHUNK_ORIGIN_FIELD: MANUAL_ORIGIN}}]) == []


@pytest.mark.unit
class TestDistinctUpstreamNamesKeepDistinctKeys:
    """Two objects or files the origin keeps apart must not share a ``doc_key``."""

    @pytest.mark.parametrize("one, other", [
        ("reports/a.txt", "/reports/a.txt"),  # S3 keys may begin with "/"
        ("a.txt", " a.txt"),
        ("a.txt", "a.txt "),
    ])
    def test_s3_object_keys(self, one, other):
        assert ident.s3_key("b", one) != ident.s3_key("b", other)

    @pytest.mark.parametrize("one, other", [
        ("notes.md", " notes.md"),  # git allows a leading space in a name
        ("docs/notes.md", "docs/notes.md "),
        ("a/b.md", "a\\b.md"),  # a backslash is an ordinary character in a git path
    ])
    def test_git_paths(self, one, other):
        assert ident.github_key("o", "r", one) != ident.github_key("o", "r", other)

    def test_merged_keys_lose_a_catalog_record(self):
        """What the collision costs: one row for two documents."""
        source = "3f0c9b1e-8d2a-4c5b-9e6f-7a8b9c0d1e2f"
        chunks = []
        for name in ("notes.md", " notes.md"):
            key = ident.github_key("o", "r", name)
            meta = ident.stamp_chunk_metadata({}, source, key, path=name, filename=name, title=name)
            chunks.append({"text": f"text of {name!r}", "metadata": meta})
        assert len(ident.records_from_chunks(chunks)) == 2

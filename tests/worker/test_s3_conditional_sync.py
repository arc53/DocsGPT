"""What an S3 sync reads again although the bucket's listing vouches for its objects (D22).

The tracer's real ``remote_worker`` and ``S3Loader`` over a fake bucket
(``tests/worker/test_document_tracer.py``).
"""

# The fixtures are imported from the tracer tests and taken by name (F811).
# ruff: noqa: F811

from __future__ import annotations

import datetime
from types import SimpleNamespace

import pytest

from docsgpt.core.settings import settings
from docsgpt.parser.file import bulk
from docsgpt.parser.parse_cache import settings_key
from docsgpt.parser.schema.base import Document
from tests.worker.test_document_tracer import (  # noqa: F401 - fixtures taken by name
    NOTES,
    NOTES_EDITED,
    S3_DATA,
    bucket,
    remote_world,
)

PDF_KEY = "reports/q1.pdf"


@pytest.fixture
def engine_aware_parser(monkeypatch):
    """Every parsed file reads as text naming the parser engine in force when it was parsed."""
    monkeypatch.setattr(settings, "DOC_PARSER_ENGINE", "anydoc")

    def _load(self, *args, **kwargs):
        return [Document(text=f"Quarterly report body as read by the {settings.DOC_PARSER_ENGINE} engine.")]

    monkeypatch.setattr(bulk.SimpleDirectoryReader, "load_data", _load)


def _pdf_texts(world) -> set:
    return {c["text"] for c in world.store().get_chunks() if c["metadata"].get("key") == PDF_KEY}


def _switch_engine(monkeypatch) -> None:
    before = settings_key()
    monkeypatch.setattr(settings, "DOC_PARSER_ENGINE", "docling")
    assert settings_key() != before


@pytest.mark.unit
class TestParseSettingsChange:
    """A document's text depends on the parse settings: once they change, its validators no longer vouch for it."""

    def test_an_unchanged_bucket_is_read_again_under_the_new_settings(
        self, remote_world, bucket, engine_aware_parser, monkeypatch,
    ):
        bucket.objects.update({PDF_KEY: b"%PDF-1.4 quarterly", "notes.md": NOTES})
        remote_world.ingest("s3", S3_DATA)
        assert _pdf_texts(remote_world) == {"Quarterly report body as read by the anydoc engine."}

        _switch_engine(monkeypatch)
        bucket.reads.clear()
        result = remote_world.sync("s3", S3_DATA)

        assert not result.get("no_changes")
        assert PDF_KEY in bucket.reads
        assert _pdf_texts(remote_world) == {"Quarterly report body as read by the docling engine."}

    def test_a_changed_bucket_reads_the_document_again_too(
        self, remote_world, bucket, engine_aware_parser, monkeypatch,
    ):
        bucket.objects.update({PDF_KEY: b"%PDF-1.4 quarterly", "notes.md": NOTES})
        remote_world.ingest("s3", S3_DATA)

        _switch_engine(monkeypatch)
        bucket.objects["notes.md"] = NOTES_EDITED
        bucket.reads.clear()
        remote_world.sync("s3", S3_DATA)

        assert PDF_KEY in bucket.reads
        assert _pdf_texts(remote_world) == {"Quarterly report body as read by the docling engine."}

    def test_the_same_settings_still_read_nothing(self, remote_world, bucket, engine_aware_parser):
        bucket.objects.update({PDF_KEY: b"%PDF-1.4 quarterly", "notes.md": NOTES})
        remote_world.ingest("s3", S3_DATA)
        bucket.reads.clear()

        assert remote_world.sync("s3", S3_DATA)["no_changes"] is True
        bucket.objects["notes.md"] = NOTES_EDITED
        remote_world.sync("s3", S3_DATA)

        assert bucket.reads == ["notes.md"]


@pytest.fixture
def flaky_parser(monkeypatch):
    """Parsed files read as their bytes, except while ``failing`` is set: then the parser raises."""
    state = {"failing": False}

    def _load(self, *args, **kwargs):
        if state["failing"]:
            raise RuntimeError("parser timeout")
        with open(self.input_files[0], "rb") as handle:
            return [Document(text=handle.read().decode("utf-8", "replace"))]

    monkeypatch.setattr(bulk.SimpleDirectoryReader, "load_data", _load)
    return state


@pytest.mark.unit
class TestParseFailure:
    """A document whose parse fails is there upstream: a failed read, not a removal, and the run is not clean."""

    def test_an_indexed_document_keeps_its_chunks_and_is_read_again_next_time(
        self, remote_world, bucket, flaky_parser,
    ):
        bucket.objects.update({PDF_KEY: b"First quarter figures.", "notes.md": NOTES})
        remote_world.ingest("s3", S3_DATA)
        assert _pdf_texts(remote_world) == {"First quarter figures."}

        bucket.objects[PDF_KEY] = b"First quarter figures, revised."
        flaky_parser["failing"] = True
        result = remote_world.sync("s3", S3_DATA)

        assert result["files_failed"] == 1 and result["files_removed"] == 0
        assert _pdf_texts(remote_world) == {"First quarter figures."}
        assert remote_world.rows()[f"s3://tracer-bucket/{PDF_KEY}"]["fetch_failures"] == 1

        # The same listing: the failed run stored no fingerprint, so the document is read again.
        flaky_parser["failing"] = False
        bucket.reads.clear()
        result = remote_world.sync("s3", S3_DATA)

        assert not result.get("no_changes")
        assert bucket.reads == [PDF_KEY]
        assert _pdf_texts(remote_world) == {"First quarter figures, revised."}
        assert not remote_world.rows()[f"s3://tracer-bucket/{PDF_KEY}"]["fetch_failures"]

    def test_a_new_document_whose_first_parse_fails_is_read_again_next_time(
        self, remote_world, bucket, flaky_parser,
    ):
        bucket.objects.update({PDF_KEY: b"First quarter figures.", "notes.md": NOTES})
        flaky_parser["failing"] = True
        remote_world.ingest("s3", S3_DATA)
        assert _pdf_texts(remote_world) == set()

        flaky_parser["failing"] = False
        bucket.reads.clear()
        result = remote_world.sync("s3", S3_DATA)

        assert not result.get("no_changes")
        assert bucket.reads == [PDF_KEY]
        assert _pdf_texts(remote_world) == {"First quarter figures."}

    def test_a_document_that_fails_on_a_sync_is_read_again_next_time(self, remote_world, bucket, flaky_parser):
        bucket.objects.update({"notes.md": NOTES})
        remote_world.ingest("s3", S3_DATA)

        bucket.objects[PDF_KEY] = b"First quarter figures."
        flaky_parser["failing"] = True
        remote_world.sync("s3", S3_DATA)
        flaky_parser["failing"] = False
        bucket.reads.clear()
        result = remote_world.sync("s3", S3_DATA)

        assert not result.get("no_changes")
        assert bucket.reads == [PDF_KEY]
        assert _pdf_texts(remote_world) == {"First quarter figures."}


def _cut_listing(bucket, monkeypatch, reached: set) -> None:
    """End the bucket's listing after the keys in ``reached``, on a page that says there is more."""
    listed = bucket.get_paginator

    def get_paginator(name):
        def paginate(Bucket, Prefix):
            contents = [obj for page in listed(name).paginate(Bucket=Bucket, Prefix=Prefix) for obj in page["Contents"]]
            return [{"Contents": [obj for obj in contents if obj["Key"] in reached], "IsTruncated": True}]

        return SimpleNamespace(paginate=paginate)

    monkeypatch.setattr(bucket, "get_paginator", get_paginator)


def _keys(world) -> set:
    return {chunk["metadata"].get("key") for chunk in world.store().get_chunks()}


def _fingerprint(world):
    from docsgpt.parser import incremental
    from docsgpt.storage.db.repositories.sources import SourcesRepository

    return incremental.manifest_fingerprint(SourcesRepository(world.pg).get_remote_files(world.store().index_id))


@pytest.mark.unit
class TestListingCutShort:
    """A listing whose last page says there is more is no proof the objects it did not reach are gone."""

    def test_a_sync_keeps_the_objects_beyond_the_cut_and_stores_no_fingerprint(
        self, remote_world, bucket, monkeypatch,
    ):
        bucket.objects.update({"a.md": NOTES, "b.md": NOTES + b" b", "c.md": NOTES + b" c"})
        remote_world.ingest("s3", S3_DATA)
        assert _keys(remote_world) == {"a.md", "b.md", "c.md"}

        _cut_listing(bucket, monkeypatch, {"a.md", "b.md"})
        result = remote_world.sync("s3", S3_DATA)

        assert result["files_removed"] == 0 and result["files_failed"] == 1
        assert _keys(remote_world) == {"a.md", "b.md", "c.md"}
        assert "s3://tracer-bucket/c.md" in remote_world.rows()
        assert _fingerprint(remote_world) is None
        # The same cut again: still kept.
        result = remote_world.sync("s3", S3_DATA)
        assert result.get("files_removed", 0) == 0 and _keys(remote_world) == {"a.md", "b.md", "c.md"}

    def test_a_rebuild_keeps_the_objects_beyond_the_cut_and_stores_no_fingerprint(
        self, remote_world, bucket, monkeypatch,
    ):
        bucket.objects.update({"a.md": NOTES, "b.md": NOTES + b" b", "c.md": NOTES + b" c"})
        remote_world.ingest("s3", S3_DATA)
        remote_world.forget_manifest()

        _cut_listing(bucket, monkeypatch, {"a.md", "b.md"})
        remote_world.sync("s3", S3_DATA)

        assert _keys(remote_world) == {"a.md", "b.md", "c.md"}
        assert _fingerprint(remote_world) is None

    def test_a_cut_that_reached_every_indexed_object_still_stores_no_fingerprint(
        self, remote_world, bucket, monkeypatch,
    ):
        bucket.objects.update({"a.md": NOTES, "b.md": NOTES + b" b"})
        remote_world.ingest("s3", S3_DATA)
        bucket.objects["c.md"] = NOTES + b" c"

        _cut_listing(bucket, monkeypatch, {"a.md", "b.md"})
        result = remote_world.sync("s3", S3_DATA)

        assert result.get("files_removed", 0) == 0 and not result.get("files_failed")
        assert _keys(remote_world) == {"a.md", "b.md"}
        assert _fingerprint(remote_world) is None


def _held(loader, key: str, etag: str, modified: str) -> None:
    from docsgpt.storage.db.document_identity import s3_key

    loader.previous = {s3_key("b", key): {"version": etag, "origin_modified_at": modified}}


@pytest.mark.unit
class TestListingTimeInMilliseconds:
    """MinIO lists ``LastModified`` with milliseconds; ``GetObject``'s header, which the index keeps, has seconds."""

    @pytest.mark.parametrize("listed, unchanged", [
        (datetime.datetime(2024, 1, 2, 3, 4, 5, 123000, tzinfo=datetime.timezone.utc), True),
        (datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc), True),
        (datetime.datetime(2024, 1, 2, 3, 4, 6, 123000, tzinfo=datetime.timezone.utc), False),
    ])
    def test_the_times_are_compared_at_whole_seconds(self, listed, unchanged):
        from docsgpt.parser.remote.s3_loader import S3Loader

        loader = S3Loader.__new__(S3Loader)
        _held(loader, "a.pdf", '"abc"', "2024-01-02T03:04:05+00:00")
        loader.listed = {"a.pdf": {"ETag": '"abc"', "LastModified": listed}}

        assert loader._unchanged("b", "a.pdf") is unchanged

    def test_only_the_changed_object_is_read(self, remote_world, bucket, monkeypatch):
        when = datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)
        bucket.objects.update({"docs/plain.md": NOTES, "chapter.txt": NOTES_EDITED})
        for key in bucket.objects:
            bucket.heads[key] = {"LastModified": when}
        paginate = bucket.get_paginator

        def ms_listing(name):
            def _paginate(Bucket, Prefix):
                pages = paginate(name).paginate(Bucket=Bucket, Prefix=Prefix)
                for page in pages:
                    for obj in page["Contents"]:
                        obj["LastModified"] = obj["LastModified"].replace(microsecond=123000)
                return pages

            return SimpleNamespace(paginate=_paginate)

        monkeypatch.setattr(bucket, "get_paginator", ms_listing)
        remote_world.ingest("s3", S3_DATA)

        bucket.objects["docs/plain.md"] = NOTES + b"More.\n"
        bucket.reads.clear()
        remote_world.sync("s3", S3_DATA)

        assert bucket.reads == ["docs/plain.md"]


@pytest.mark.unit
def test_the_first_sync_after_the_download_rules_were_added_reads_everything_once(remote_world, bucket):
    """Records from before 1.4.0 name no download rules: every object is read again, and nothing is embedded."""
    from docsgpt.storage.db.repositories.sources import SourcesRepository
    from tests.worker.test_document_tracer import OWNER, SOURCE_ID

    bucket.objects.update({"notes.md": NOTES, "other.md": NOTES_EDITED})
    remote_world.ingest("s3", S3_DATA)
    repo = SourcesRepository(remote_world.pg)
    manifest = repo.get_remote_files(SOURCE_ID)
    manifest.pop("fingerprint")
    for record in manifest["files"].values():
        record["fetch"]["inputs"].pop("policy")
    repo.update(SOURCE_ID, OWNER, {"remote_files": manifest})
    remote_world.embedded.clear()
    bucket.reads.clear()

    remote_world.sync("s3", S3_DATA)

    assert sorted(bucket.reads) == ["notes.md", "other.md"]
    assert not remote_world.embedded
    bucket.reads.clear()
    bucket.objects["notes.md"] = NOTES + b" More."
    remote_world.sync("s3", S3_DATA)
    assert bucket.reads == ["notes.md"]

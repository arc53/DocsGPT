"""S3 rejects excluded objects without turning a skipped revision into an indexed one."""

import io
from unittest.mock import MagicMock

import pytest

from docsgpt.core.settings import settings
from docsgpt.parser.connectors.listing_filter import EXCLUDED_TYPE, FILE_TOO_BIG
from docsgpt.parser.file.bulk import SimpleDirectoryReader
from docsgpt.parser.incremental import EMPTY, NO_TEXT, UNDECODABLE
from docsgpt.parser.remote.s3_loader import S3Loader
from docsgpt.parser.schema.base import Document

INPUT = {"aws_access_key_id": "k", "aws_secret_access_key": "s", "bucket": "b"}


class Body(io.BytesIO):
    """Simulate an S3 stream, including short reads, and record consumption even after close."""

    def __init__(self, data: bytes, *, short: bool = False) -> None:
        super().__init__(data)
        self.short = short
        self.consumed = 0
        self.requests: list[int] = []

    def read(self, size: int = -1) -> bytes:
        self.requests.append(size)
        chunk = super().read(min(3, size) if self.short else size)
        self.consumed += len(chunk)
        return chunk


@pytest.fixture
def loader(monkeypatch: pytest.MonkeyPatch) -> S3Loader:
    """A bucket with a 10-byte cap and no network access."""
    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", 10)
    monkeypatch.setattr(settings, "INGEST_EXCLUDE_TYPES", [".log", "audio/*", "application/zip"])
    client = MagicMock()
    monkeypatch.setattr("docsgpt.parser.remote.s3_loader.boto3.client", lambda *a, **kw: client)
    instance = S3Loader()
    instance.s3_client = client
    return instance


def _list(loader: S3Loader, *objects: dict) -> None:
    """Supply the facts ListObjectsV2 has before a GET."""
    loader.s3_client.get_paginator.return_value.paginate.return_value = [{"Contents": list(objects)}]


def test_filters_before_counting_or_matching_validators(loader: S3Loader, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "INGEST_MAX_FILES", 1)
    _list(
        loader,
        {"Key": "kept.md", "Size": 11, "ETag": '"old"'},
        {"Key": "skip.LOG", "Size": 3},
        {"Key": "fits.txt", "Size": 10},
    )
    loader.previous = {"s3://b/kept.md": {"version": '"old"'}}
    loader.s3_client.get_object.return_value = {"Body": Body(b"0123456789"), "ContentLength": 10}

    assert [doc.text for doc in loader.load_data(INPUT)] == ["0123456789"]
    loader.s3_client.get_object.assert_called_once_with(Bucket="b", Key="fits.txt")
    assert not loader.not_modified
    assert loader.skipped["kept.md"].version == '"old"'
    assert loader.skipped["kept.md"].limit == 10
    assert {key: entry.reason for key, entry in loader.skipped.items()} == {
        "kept.md": FILE_TOO_BIG, "skip.LOG": EXCLUDED_TYPE,
    }


@pytest.mark.parametrize(
    "headers, reason",
    [
        ({"ContentLength": 11}, FILE_TOO_BIG),
        ({"ContentLength": "11"}, FILE_TOO_BIG),
        ({"ContentType": "AuDio/wav"}, EXCLUDED_TYPE),
        ({"ContentType": "Application/ZIP; charset=UTF-8"}, EXCLUDED_TYPE),
    ],
)
def test_rechecks_get_headers_before_read_and_closes(loader: S3Loader, headers: dict, reason: str) -> None:
    _list(loader, {"Key": "a.txt", "Size": 4, "ETag": '"listed"'})
    body = Body(b"larger than expected")
    loader.s3_client.get_object.return_value = {"Body": body, "ETag": '"returned"', **headers}

    assert loader.load_data(INPUT) == []
    assert body.closed and not body.requests
    assert loader.skipped["a.txt"].reason == reason
    assert loader.skipped["a.txt"].version == '"returned"'
    assert not loader.fetch_failed and not loader.object_facts


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("length", [9, 10, 11, 24])
def test_unknown_size_is_bounded_even_on_short_reads(loader: S3Loader, length: int, short: bool) -> None:
    _list(loader, {"Key": "a.txt"})
    body = Body(b"x" * length, short=short)
    loader.s3_client.get_object.return_value = {"Body": body}

    docs = loader.load_data(INPUT)
    assert body.closed and body.consumed == min(length, 11)
    assert all(0 < size <= 11 for size in body.requests)
    if length <= 10:
        assert [doc.text for doc in docs] == ["x" * length]
        assert not loader.skipped
    else:
        assert not docs
        assert loader.skipped["a.txt"].reason == FILE_TOO_BIG


def test_a_falsely_small_size_does_not_pass_partial_bytes_to_the_parser(loader: S3Loader) -> None:
    _list(loader, {"Key": "a.pdf", "Size": 2})
    body = Body(b"x" * 25)
    loader.s3_client.get_object.return_value = {"Body": body, "ContentLength": 2}
    loader._process_document = MagicMock()
    assert not loader.load_data(INPUT)
    assert body.closed and body.consumed == 11
    loader._process_document.assert_not_called()
    assert loader.skipped["a.pdf"].reason == FILE_TOO_BIG


def test_a_body_is_closed_when_the_stream_raises(loader: S3Loader) -> None:
    body = MagicMock()
    body.read.side_effect = OSError("stream interrupted")
    loader.s3_client.get_object.return_value = {"Body": body}
    with pytest.raises(OSError, match="stream interrupted"):
        loader.get_object_content("b", "a.txt")
    body.close.assert_called_once_with()


def test_zero_disables_only_the_byte_cap_and_a_new_load_forgets_skips(
    loader: S3Loader, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _list(loader, {"Key": "a.txt", "Size": 22}, {"Key": "a.log", "Size": 22})
    body = Body(b"x" * 22)
    loader.s3_client.get_object.return_value = {"Body": body, "ContentLength": 22}
    assert not loader.load_data(INPUT)
    loader.s3_client.get_object.assert_not_called()
    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", 0)

    assert [doc.text for doc in loader.load_data(INPUT)] == ["x" * 22]
    assert body.closed and set(loader.skipped) == {"a.log"}


def test_policy_is_in_the_listing_fingerprint(loader: S3Loader, monkeypatch: pytest.MonkeyPatch) -> None:
    _list(loader, {"Key": "a.txt", "Size": 11, "ETag": '"e"'})
    before = loader.sync_fingerprint(INPUT)
    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", 11)
    raised = loader.sync_fingerprint(INPUT)
    assert raised and raised != before
    monkeypatch.setattr(settings, "INGEST_EXCLUDE_TYPES", ["text/*"])
    assert loader.sync_fingerprint(INPUT) != raised


def test_no_page_is_not_proof_of_an_empty_bucket(loader: S3Loader) -> None:
    loader.s3_client.get_paginator.return_value.paginate.return_value = []
    assert loader.sync_fingerprint(INPUT) is None
    assert loader.load_data(INPUT) == []
    assert not loader.listing_complete


@pytest.mark.parametrize("code", ["NoSuchBucket", "AccessDenied"])
def test_a_bucket_or_permission_error_is_not_a_confirmed_deletion(loader: S3Loader, code: str) -> None:
    from botocore.exceptions import ClientError

    _list(loader, {"Key": "old.txt"})
    loader.s3_client.get_object.side_effect = ClientError(
        {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "GetObject",
    )
    assert not loader.load_data(INPUT)
    assert not loader.gone
    assert "old.txt" in loader.fetch_failed


MPEG_TS = b"\x47\x40\x00\x10\xff\xb0\x0d\x00"


def _parses_to(monkeypatch: pytest.MonkeyPatch, *documents: Document) -> None:
    """Have the directory reader return these documents without running a parser."""
    monkeypatch.setattr(SimpleDirectoryReader, "load_data", lambda self: list(documents))


@pytest.mark.parametrize(
    "key, data, reason",
    [
        ("pkg/__init__.py", b"", EMPTY),
        ("blank.md", b" \n\t ", EMPTY),
        ("wide.txt", "\u3000\u00a0\n".encode(), EMPTY),
        ("blank.mdx", b" \n\t ", EMPTY),
        ("empty.docx", b"", EMPTY),
        ("latin.txt", "caf\xe9".encode("latin-1"), UNDECODABLE),
        ("clip.ts", MPEG_TS, UNDECODABLE),
    ],
)
def test_an_object_read_whole_with_no_text_is_a_skip(loader: S3Loader, key: str, data: bytes, reason: str) -> None:
    _list(loader, {"Key": key, "Size": len(data), "ETag": '"e"'})
    loader.s3_client.get_object.return_value = {"Body": Body(data), "ContentLength": len(data), "ETag": '"e"'}

    assert loader.load_data(INPUT) == []
    assert loader.skipped[key].to_dict() == {"id": key, "path": key, "version": '"e"', "reason": reason}
    assert not loader.fetch_failed and not loader.listing_changed


def test_a_zero_byte_object_is_empty_whatever_its_type(loader: S3Loader) -> None:
    """The listing gives the size of a file the loader never reads, so its type is no reason to warn."""
    _list(loader, {"Key": "_SUCCESS", "Size": 0}, {"Key": "empty.log", "Size": 0}, {"Key": "empty.txt", "Size": 0})
    loader.s3_client.get_object.return_value = {
        "Body": Body(b""), "ContentLength": 0, "ContentType": "application/zip",
    }

    assert loader.load_data(INPUT) == []
    loader.s3_client.get_object.assert_called_once_with(Bucket="b", Key="empty.txt")
    assert {key: entry.reason for key, entry in loader.skipped.items()} == dict.fromkeys(
        ("_SUCCESS", "empty.log", "empty.txt"), EMPTY,
    )
    assert not loader.fetch_failed


@pytest.mark.parametrize("documents", [[], [Document(text="")], [Document(text=" \n")]])
def test_a_document_that_parses_to_no_text_is_a_skip(
    loader: S3Loader, monkeypatch: pytest.MonkeyPatch, documents: list,
) -> None:
    _parses_to(monkeypatch, *documents)
    _list(loader, {"Key": "a.docx", "Size": 4})
    loader.s3_client.get_object.return_value = {"Body": Body(b"docx"), "ContentLength": 4}

    assert loader.load_data(INPUT) == []
    assert loader.skipped["a.docx"].reason == NO_TEXT
    assert not loader.fetch_failed


@pytest.mark.parametrize(
    "document",
    [
        Document(text="", extra_info={"ocr_pages_failed": 2}),
        Document(text="", parse={"partial": True}),
    ],
)
def test_no_text_after_an_incomplete_ocr_is_still_a_failure(
    loader: S3Loader, monkeypatch: pytest.MonkeyPatch, document: Document,
) -> None:
    """Pages OCR could not read may hold text: only a complete parse shows there is none."""
    _parses_to(monkeypatch, document)
    _list(loader, {"Key": "scan.pdf", "Size": 4})
    loader.s3_client.get_object.return_value = {"Body": Body(b"scan"), "ContentLength": 4}

    assert loader.load_data(INPUT) == []
    assert "scan.pdf" in loader.fetch_failed and not loader.skipped


@pytest.mark.parametrize("data, length", [(b"", 4), (b"", None), (b"caf\xc3", None)])
def test_a_short_read_with_no_text_is_still_a_failure(loader: S3Loader, data: bytes, length: int | None) -> None:
    """A read cut short, against the response's length or the listed size, says nothing of the whole object."""
    _list(loader, {"Key": "a.txt", "Size": 5 if length is None else length})
    headers = {} if length is None else {"ContentLength": length}
    loader.s3_client.get_object.return_value = {"Body": Body(data), **headers}

    assert loader.load_data(INPUT) == []
    assert "a.txt" in loader.fetch_failed and not loader.skipped


TYPED_BY_EXTENSION = [
    ("app.ts", "video/mp2t"),
    ("report.docx", "application/zip"),
    ("figures.xlsx", "application/zip"),
    ("slides.pptx", "Application/ZIP; charset=binary"),
]


@pytest.fixture
def default_types(loader: S3Loader, monkeypatch: pytest.MonkeyPatch) -> S3Loader:
    """The exclusions a deployment starts with, which name both MIME types."""
    monkeypatch.setattr(settings, "INGEST_EXCLUDE_TYPES", type(settings).model_fields["INGEST_EXCLUDE_TYPES"].default)
    _parses_to(monkeypatch, Document(text="content"))
    return loader


def _get(loader: S3Loader, key: str, mime: str, data: bytes = b"content") -> list[Document]:
    """Load a bucket of one object stored with this content type."""
    _list(loader, {"Key": key, "Size": len(data)})
    loader.s3_client.get_object.return_value = {"Body": Body(data), "ContentLength": len(data), "ContentType": mime}
    return loader.load_data(INPUT)


@pytest.mark.parametrize("key, mime", TYPED_BY_EXTENSION)
def test_a_readable_file_stored_with_a_misleading_type_is_read(default_types: S3Loader, key: str, mime: str) -> None:
    assert [doc.text for doc in _get(default_types, key, mime)] == ["content"]
    assert not default_types.skipped and not default_types.fetch_failed


@pytest.mark.parametrize(
    "key, mime",
    [("app.ts", "video/mp4"), ("app.ts", "application/zip"), ("app.js", "video/mp2t"), ("report.docx", "video/mp2t"),
     ("report.odt", "application/zip")],
)
def test_any_other_excluded_type_is_still_skipped(default_types: S3Loader, key: str, mime: str) -> None:
    assert _get(default_types, key, mime) == []
    assert default_types.skipped[key].reason == EXCLUDED_TYPE


@pytest.mark.parametrize("key, mime", TYPED_BY_EXTENSION)
def test_the_extension_and_size_rules_still_apply_to_them(
    default_types: S3Loader, monkeypatch: pytest.MonkeyPatch, key: str, mime: str,
) -> None:
    assert _get(default_types, key, mime, b"x" * 11) == []
    assert default_types.skipped[key].reason == FILE_TOO_BIG
    monkeypatch.setattr(settings, "INGEST_EXCLUDE_TYPES", [key.rpartition(".")[2]])
    assert _get(default_types, key, mime) == []
    assert default_types.skipped[key].reason == EXCLUDED_TYPE


def test_a_video_named_ts_is_a_skip_not_a_failure(default_types: S3Loader) -> None:
    assert _get(default_types, "clip.ts", "video/mp2t", MPEG_TS) == []
    assert default_types.skipped["clip.ts"].reason == UNDECODABLE
    assert not default_types.fetch_failed

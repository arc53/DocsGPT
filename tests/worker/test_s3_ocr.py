"""OCR warnings and the indexed copies they describe during S3 syncs and recovery."""

# The tracer's fake S3 bucket and in-memory index are fixtures taken by name.
# ruff: noqa: F811

from pathlib import Path
from typing import Any

import pytest

from docsgpt import worker
from docsgpt.core.settings import settings
from docsgpt.parser import incremental
from docsgpt.parser.file.base_parser import OcrRefusedError
from docsgpt.parser.file.bulk import SimpleDirectoryReader
from docsgpt.parser.file.ocr_parser import OcrLanguageError
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from tests.worker.test_document_tracer import (  # noqa: F401
    NOTES,
    OWNER,
    S3_DATA,
    SOURCE_ID,
    FakeBucket,
    RemoteWorld,
    bucket,
    remote_world,
)
from tests.worker.test_s3_removal import api  # noqa: F401
from tests.worker.test_s3_conditional_sync import _keys
from tests.worker.test_s3_retention import LARGE, _manifest, _status

pytestmark = pytest.mark.unit
SCAN = "reports/scan.pdf"
SCAN_KEY = f"s3://tracer-bucket/{SCAN}"
WARNING = {"unavailable": ["deu"]}


def _source_warning(world: RemoteWorld) -> dict | None:
    """Read the current warning from the persisted source, independently of the last event."""
    return SourcesRepository(world.pg).get(SOURCE_ID, OWNER)["metadata"].get("ocr_language_warning")


def _failures(world: RemoteWorld) -> dict:
    """The indexed files whose last read failed, as the source keeps them."""
    return SourcesRepository(world.pg).get(SOURCE_ID, OWNER)["metadata"].get(worker.FETCH_FAILURES_KEY) or {}


@pytest.fixture
def packs(monkeypatch: pytest.MonkeyPatch) -> dict[bytes, dict]:
    """Read the same text before and after repair, using the object bytes to select a pack."""
    issues = {b"scan": WARNING}

    def read(reader: SimpleDirectoryReader, path: Path, **kwargs: Any) -> tuple[str, dict]:
        """Simulate the PDF parser without contacting an OCR engine."""
        data = path.read_bytes()
        if data == b"no text":
            raise OcrLanguageError(issues.get(data, WARNING), path.name)
        metadata = {"ocr_language_warning": issues[data]} if data in issues else {}
        return "the readable text layer", metadata

    monkeypatch.setattr(SimpleDirectoryReader, "_read_file", read)
    return issues


@pytest.mark.parametrize("content", [b"scan", b"no text"])
def test_failed_store_change_reports_the_object_and_missing_pack(
    remote_world: RemoteWorld, bucket: FakeBucket, packs: dict, content: bytes,
    published: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real loader reports both partial PDFs and files it could not read at all."""
    bucket.objects["notes.md"] = NOTES
    remote_world.ingest("s3", S3_DATA)
    remote_world.embedded.clear()
    repo = SourcesRepository(remote_world.pg)
    repo.set_metadata_key(SOURCE_ID, OWNER, "vector_store", "pgvector")
    monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
    pending = {"indexed": "pgvector", "configured": "faiss", "token": "confirmed"}
    repo.set_metadata_key(SOURCE_ID, OWNER, "store_rebuild", pending)
    bucket.objects[SCAN] = content

    result = worker.sync(
        remote_world.task, S3_DATA, "tracer", OWNER, "s3", "never", directory=remote_world.directory,
        doc_id=SOURCE_ID, store_rebuild={"token": pending["token"]},
    )

    assert not remote_world.embedded
    assert repo.get(SOURCE_ID, OWNER)["metadata"]["vector_store"] == "pgvector"
    kind, event = published[-1]
    assert kind == "source.ingest.failed" and event["reason"] == "ocr_language_packs"
    assert result["reason"] == event["reason"]
    assert result["ocr_language_warning"] == event["ocr_language_warning"] == {**WARNING, "files": [SCAN]}
    assert SCAN in event["error"] and "deu" in event["error"] and "TESSERACT_LANGS" in event["error"]


@pytest.mark.parametrize("other_change", [False, True])
def test_repair_refreshes_the_catalog_when_the_text_is_identical(
    remote_world: RemoteWorld, bucket: FakeBucket, packs: dict, published: list, other_change: bool,
) -> None:
    """An empty chunk diff must still replace the old file-level parse record."""
    bucket.objects[SCAN] = b"scan"
    remote_world.ingest("s3", S3_DATA)
    before = remote_world.rows()[SCAN_KEY]
    assert before["parse"]["partial"]
    assert "fetch" not in _manifest(remote_world)["files"][SCAN]
    assert _source_warning(remote_world) == {**WARNING, "files": [SCAN]}
    remote_world.embedded.clear()
    packs.clear()
    if other_change:
        bucket.objects["notes.md"] = NOTES

    result = remote_world.sync("s3", S3_DATA)

    after = remote_world.rows()[SCAN_KEY]
    assert not after["parse"].get("partial")
    assert not after["parse"].get("ocr", {}).get("language_warning")
    assert after["indexed_at"] == before["indexed_at"]
    assert "the readable text layer" not in remote_world.embedded
    assert not _source_warning(remote_world)
    assert "ocr_language_warning" not in result and "ocr_language_warning" not in published[-1][1]
    assert _manifest(remote_world)["files"][SCAN]["fetch"]["version"] == bucket.etag(SCAN)
    bucket.reads.clear()
    assert remote_world.sync("s3", S3_DATA)["no_changes"]
    assert not bucket.reads


@pytest.mark.parametrize("record_only", [False, True])
def test_new_or_changed_pack_warning_updates_an_unchanged_document(
    remote_world: RemoteWorld, bucket: FakeBucket, packs: dict, monkeypatch: pytest.MonkeyPatch, record_only: bool,
) -> None:
    """Reparsing the same bytes can change just the set of unavailable languages."""
    if record_only:
        # The loader drops metadata that differs across pages, but retains the file's parse.
        monkeypatch.setattr("docsgpt.parser.remote.s3_loader.carried_parser_metadata", lambda docs, name: {})
    packs.clear()
    bucket.objects[SCAN] = b"scan"
    remote_world.ingest("s3", S3_DATA)
    remote_world.embedded.clear()
    monkeypatch.setattr(settings, "OCR_LANGS", "eng+deu+fra")

    for issue in (WARNING, {"unverified": ["fra"]}):
        packs[b"scan"] = issue
        result = remote_world.sync("s3", S3_DATA)
        record = remote_world.rows()[SCAN_KEY]["parse"]
        assert record["partial"] and record["ocr"]["language_warning"] == issue
        assert _source_warning(remote_world) == result["ocr_language_warning"] == {**issue, "files": [SCAN]}
        assert "fetch" not in _manifest(remote_world)["files"][SCAN]
        assert not remote_world.embedded


@pytest.mark.parametrize("other_change", [False, True])
def test_failed_catalog_refresh_leaves_the_parse_retryable(
    remote_world: RemoteWorld, bucket: FakeBucket, packs: dict, monkeypatch: pytest.MonkeyPatch,
    other_change: bool,
) -> None:
    """Chunk metadata cannot repair a lost file-level parse, so retry before accepting validators."""
    bucket.objects[SCAN] = b"scan"
    remote_world.ingest("s3", S3_DATA)
    packs.clear()
    if other_change:
        bucket.objects["notes.md"] = NOTES

    def fail(*args: Any) -> None:
        """Fail just the catalog update, after reading the repaired document."""
        raise RuntimeError("catalog unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(SourceDocumentsRepository, "upsert", fail)
        with pytest.raises(RuntimeError, match="catalog unavailable"):
            remote_world.sync("s3", S3_DATA)
    assert _source_warning(remote_world) == {**WARNING, "files": [SCAN]}
    assert "fetch" not in _manifest(remote_world)["files"][SCAN]
    remote_world.sync("s3", S3_DATA)
    assert not remote_world.rows()[SCAN_KEY]["parse"].get("partial")
    assert not _source_warning(remote_world)


@pytest.mark.parametrize("mode", ["only_skip", "incremental", "full"])
def test_oversized_replacement_keeps_the_indexed_warning_until_a_successful_read(
    remote_world: RemoteWorld, bucket: FakeBucket, packs: dict, published: list,
    mode: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A size exclusion can outlive the pack problem on the worker."""
    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", len(NOTES))
    bucket.objects[SCAN] = b"scan"
    remote_world.ingest("s3", S3_DATA)
    previous = remote_world.rows()[SCAN_KEY]["parse"]
    packs.clear()
    bucket.objects[SCAN] = LARGE
    if mode != "only_skip":
        bucket.objects["notes.md"] = NOTES
    if mode == "full":
        remote_world.staged = True
        remote_world.forget_manifest()
    bucket.reads.clear()

    for attempt in range(2):
        result = remote_world.sync("s3", S3_DATA)
        assert result["s3_skipped"] == {"files": 1, "retained": 1}
        assert _source_warning(remote_world) == {**WARNING, "files": [SCAN]}
        assert published[-1][1]["ocr_language_warning"] == result["ocr_language_warning"] == {
            **WARNING, "files": [SCAN],
        }
        assert remote_world.rows()[SCAN_KEY]["parse"] == previous
        assert SCAN not in bucket.reads
        if attempt:
            assert result["no_changes"]

    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", 0)
    result = remote_world.sync("s3", S3_DATA)
    assert SCAN in bucket.reads
    assert not _source_warning(remote_world)
    assert "ocr_language_warning" not in result and "s3_skipped" not in result
    assert not remote_world.rows()[SCAN_KEY]["parse"].get("partial")


@pytest.fixture
def source(
    remote_world: RemoteWorld, bucket: FakeBucket, packs: dict, monkeypatch: pytest.MonkeyPatch,
) -> RemoteWorld:
    """Two indexed PDFs with different language problems, both now too large to fetch."""
    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", len(NOTES))
    packs[b"other"] = {"unverified": ["fra"]}
    bucket.objects.update({SCAN: b"scan", "other.pdf": b"other"})
    remote_world.ingest("s3", S3_DATA)
    bucket.objects.update({SCAN: LARGE, "other.pdf": LARGE})
    remote_world.sync("s3", S3_DATA)
    return remote_world


@pytest.mark.parametrize("explicit", [False, True])
def test_removal_drops_only_the_affected_files_packs(
    source: RemoteWorld, api: Any, bucket: FakeBucket, published: list, explicit: bool,
) -> None:
    """Both deletion paths must trim the aggregate even if the next listing is unchanged."""
    for path, expected in ((SCAN, {"files": ["other.pdf"], "unverified": ["fra"]}), ("other.pdf", None)):
        if explicit:
            confirmed = next(item for item in api().json["files"] if item["path"] == path)
            assert api("DELETE", confirmed).status_code == 200
            assert _source_warning(source) == expected
        else:
            del bucket.objects[path]
        result = source.sync("s3", S3_DATA)
        assert _source_warning(source) == expected
        assert result.get("ocr_language_warning") == published[-1][1].get("ocr_language_warning") == expected
        assert f"s3://tracer-bucket/{path}" not in source.rows()
        if explicit:
            assert result["no_changes"] and path in bucket.objects


def test_failed_download_keeps_the_indexed_warning_beside_new_pack_failures(
    remote_world: RemoteWorld, bucket: FakeBucket, packs: dict, published: list,
) -> None:
    """A failed fetch cannot prove the earlier extraction complete."""
    bucket.objects[SCAN] = b"scan"
    remote_world.ingest("s3", S3_DATA)
    bucket.failing[SCAN] = "AccessDenied"
    packs[b"other"] = {"unverified": ["fra"]}
    bucket.objects["other.pdf"] = b"other"
    result = remote_world.sync("s3", S3_DATA)

    assert result["files_failed"] == 1
    warning = _source_warning(remote_world)
    assert warning == result["ocr_language_warning"] == published[-1][1]["ocr_language_warning"]
    assert set(warning["files"]) == {SCAN, "other.pdf"}
    assert warning["unavailable"] == ["deu"] and warning["unverified"] == ["fra"]


def test_explicit_removal_keeps_pack_errors_for_scans_with_no_catalog_row(
    source: RemoteWorld, api: Any, bucket: FakeBucket, packs: dict,
) -> None:
    """An omitted scan has no catalog row to reconstruct its pack codes from."""
    packs[b"no text"] = {"unavailable": ["ita"]}
    bucket.objects["blank.pdf"] = b"no text"
    source.sync("s3", S3_DATA)
    assert set(_source_warning(source)["files"]) == {SCAN, "other.pdf", "blank.pdf"}
    for retained in api().json["files"]:
        assert api("DELETE", retained).status_code == 200
    assert _source_warning(source) == {"files": ["blank.pdf"], "unavailable": ["ita"]}


def test_repair_is_visible_when_the_completion_event_is_sent(
    remote_world: RemoteWorld, bucket: FakeBucket, packs: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that refetches immediately on completion must see the updated source."""
    bucket.objects[SCAN] = b"scan"
    remote_world.ingest("s3", S3_DATA)
    packs.clear()
    observed = []

    def capture(user: str, actor: str | None, event: str, payload: dict, **kwargs: Any) -> None:
        """Observe both the source and the completion payload before the task returns."""
        if event == "source.ingest.completed":
            observed.append((_source_warning(remote_world), payload.get("ocr_language_warning")))

    monkeypatch.setattr(worker, "_publish_source_event", capture)
    remote_world.sync("s3", S3_DATA)
    assert observed == [(None, None)]


def test_unchanged_sync_exposes_only_public_codes_and_indexed_keys(source: RemoteWorld, published: list) -> None:
    """An older saved warning may include internal diagnostics or names no longer in the index."""
    repo = SourcesRepository(source.pg)
    repo.set_metadata_key(SOURCE_ID, OWNER, "ocr_language_warning", {
        "files": [SCAN, "other.pdf", "/tmp/unknown.pdf"], "unavailable": ["deu", "bad\nvalue"],
        "unverified": ["fra"], "stderr": "internal diagnostic",
    })

    result = source.sync("s3", S3_DATA)

    assert result["no_changes"]
    assert result["ocr_language_warning"] == published[-1][1]["ocr_language_warning"] == {
        "files": [SCAN, "other.pdf"], "unavailable": ["deu"], "unverified": ["fra"],
    }


def test_failed_staged_repair_keeps_the_live_copys_warnings_until_retry(
    source: RemoteWorld, packs: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful parse alone does not make the repaired copy searchable."""
    before = source.rows()
    warning = _source_warning(source)
    assert set(warning["files"]) == {SCAN, "other.pdf"}
    source.staged = True
    old = _manifest(source)
    old["settings"] = "previous chunking"
    SourcesRepository(source.pg).update(SOURCE_ID, OWNER, {"remote_files": old})
    monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", 0)
    packs.clear()
    source.fail_after = 0

    with pytest.raises(RuntimeError, match="embedding service down"):
        source.sync("s3", S3_DATA)

    assert _source_warning(source) == warning
    assert source.rows() == before
    source.fail_after = None
    source.sync("s3", S3_DATA)
    assert not _source_warning(source)
    assert all(not row["parse"].get("partial") for row in source.rows().values())


IMAGE = "scans/receipt.png"
READ_IMAGE = "words in the picture"
OCR_OFF = {"parsing": {"ocr": "off"}}


@pytest.fixture
def images(bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch) -> dict[str, Exception]:
    """A bucket of a note, a PDF and an image on a server with OCR on; ``{suffix: error}`` fails a parse."""
    monkeypatch.setattr(settings, "OCR_ENABLED", True)
    errors: dict[str, Exception] = {}

    def read(reader: SimpleDirectoryReader, path: Path, **kwargs: Any) -> tuple[str, dict]:
        """Simulate the parsers without contacting an OCR engine."""
        if path.suffix in errors:
            raise errors[path.suffix]
        return (READ_IMAGE if path.suffix == ".png" else "the readable text layer"), {}

    monkeypatch.setattr(SimpleDirectoryReader, "_read_file", read)
    bucket.objects.update({"notes.md": NOTES, "report.pdf": b"%PDF text", IMAGE: b"pixels"})
    return errors


def _sync(world: RemoteWorld, config: dict | None = None) -> dict:
    """Sync with the source's own config, as the API and the scheduler queue it."""
    return worker.remote_worker(
        world.task, S3_DATA, "tracer", OWNER, "s3", directory=world.directory,
        operation_mode="sync", doc_id=SOURCE_ID, config=config,
    )


def _skips(world: RemoteWorld) -> dict[str, str]:
    """The reason of every skip the last sync recorded."""
    return {path: skip.reason for path, skip in incremental.stored_skipped_files(_manifest(world)).items()}


def _image_texts(world: RemoteWorld) -> set[str]:
    """What the index holds of the image."""
    return {chunk["text"] for chunk in world.store().get_chunks() if chunk["metadata"].get("key") == IMAGE}


@pytest.mark.parametrize("switch", ["server", "source"])
def test_turning_ocr_on_makes_the_next_sync_read_the_images(
    remote_world: RemoteWorld, bucket: FakeBucket, images: dict, monkeypatch: pytest.MonkeyPatch, switch: str,
) -> None:
    """Either switch: off names the image without reading it, on reads it, and then nothing is left to do."""
    config = OCR_OFF if switch == "source" else None
    monkeypatch.setattr(settings, "OCR_ENABLED", switch == "source")
    worker.remote_worker(
        remote_world.task, S3_DATA, "tracer", OWNER, "s3", directory=remote_world.directory,
        source_id=SOURCE_ID, config=config,
    )
    assert IMAGE not in bucket.reads
    assert _sync(remote_world, config)["no_changes"]
    assert _status(remote_world) == {"files": 1, "retained": 0}
    assert _skips(remote_world) == {IMAGE: incremental.IMAGE_OCR_OFF}

    monkeypatch.setattr(settings, "OCR_ENABLED", True)
    bucket.reads.clear()
    result = _sync(remote_world)

    assert bucket.reads.count(IMAGE) == 1
    assert result["files_added"] == 1
    assert _image_texts(remote_world) == {READ_IMAGE}
    assert not _status(remote_world) and not _skips(remote_world)
    bucket.reads.clear()
    assert _sync(remote_world)["no_changes"]
    assert not bucket.reads


@pytest.mark.parametrize("rebuild", [False, True])
@pytest.mark.parametrize("switch", ["server", "source"])
def test_turning_ocr_off_keeps_the_indexed_image_as_an_older_copy(
    remote_world: RemoteWorld, bucket: FakeBucket, images: dict, published: list,
    monkeypatch: pytest.MonkeyPatch, switch: str, rebuild: bool,
) -> None:
    remote_world.ingest("s3", S3_DATA)
    row = remote_world.rows()[f"s3://tracer-bucket/{IMAGE}"]
    if rebuild:
        remote_world.staged = True
        remote_world.forget_manifest()
    bucket.reads.clear()
    config = OCR_OFF if switch == "source" else None
    monkeypatch.setattr(settings, "OCR_ENABLED", switch == "source")

    for run in range(2):
        result = _sync(remote_world, config)

        assert IMAGE not in bucket.reads
        assert result["s3_skipped"] == published[-1][1]["s3_skipped"] == {"files": 1, "retained": 1}
        assert result["skipped"] == {incremental.IMAGE_OCR_OFF: 1}
        assert _status(remote_world) == {"files": 1, "retained": 1}
        assert _image_texts(remote_world) == {READ_IMAGE}
        assert remote_world.rows()[f"s3://tracer-bucket/{IMAGE}"]["version"] == row["version"]
    assert result["no_changes"]

    # On again: the image is read, and nothing of the notice is left.
    monkeypatch.setattr(settings, "OCR_ENABLED", True)
    _sync(remote_world)
    assert bucket.reads.count(IMAGE) == 1
    assert _image_texts(remote_world) == {READ_IMAGE}
    assert not _status(remote_world)


def test_an_image_deleted_from_the_bucket_drops_its_older_copy(
    remote_world: RemoteWorld, bucket: FakeBucket, images: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A complete listing without the image removes the copy a skip had kept."""
    remote_world.ingest("s3", S3_DATA)
    monkeypatch.setattr(settings, "OCR_ENABLED", False)
    _sync(remote_world)
    del bucket.objects[IMAGE]

    _sync(remote_world)

    assert _keys(remote_world) == {"notes.md", "report.pdf"}
    assert not _status(remote_world)


@pytest.mark.parametrize("error", [OcrRefusedError("budget", "Usage quota reached."), RuntimeError("engine down")])
@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("earlier", [incremental.IMAGE_OCR_OFF, "excluded_type"])
def test_an_image_ocr_could_not_read_is_no_longer_said_to_be_skipped_by_type(
    remote_world: RemoteWorld, bucket: FakeBucket, images: dict, monkeypatch: pytest.MonkeyPatch,
    error: Exception, indexed: bool, earlier: str,
) -> None:
    """OCR is on now, so the earlier reason is untrue. The image is retried, and an indexed copy stays."""
    monkeypatch.setattr(settings, "OCR_ENABLED", indexed)
    remote_world.ingest("s3", S3_DATA)
    monkeypatch.setattr(settings, "OCR_ENABLED", False)
    _sync(remote_world)
    repo = SourcesRepository(remote_world.pg)
    manifest = _manifest(remote_world)
    manifest["skipped"][0]["reason"] = earlier
    repo.update(SOURCE_ID, OWNER, {"remote_files": manifest})
    monkeypatch.setattr(settings, "OCR_ENABLED", True)
    images[".png"] = error

    _sync(remote_world)

    assert not _skips(remote_world) and not _status(remote_world)
    assert _image_texts(remote_world) == ({READ_IMAGE} if indexed else set())
    if indexed and isinstance(error, RuntimeError):
        # Still failing: read again, and still said to have failed.
        bucket.reads.clear()
        _sync(remote_world)
        assert bucket.reads.count(IMAGE) == 1
        assert _failures(remote_world)[IMAGE]["failures"] == 2
    images.clear()
    bucket.reads.clear()
    _sync(remote_world)
    assert bucket.reads.count(IMAGE) == 1
    assert _image_texts(remote_world) == {READ_IMAGE}
    assert not _failures(remote_world)
    bucket.reads.clear()
    assert _sync(remote_world)["no_changes"]
    assert not bucket.reads


def test_a_failed_image_is_read_again_after_a_sync_that_stopped_part_way(
    remote_world: RemoteWorld, bucket: FakeBucket, images: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The manifest saved before the index changes must not vouch for the image either."""
    remote_world.ingest("s3", S3_DATA)
    monkeypatch.setattr(settings, "OCR_ENABLED", False)
    _sync(remote_world)
    monkeypatch.setattr(settings, "OCR_ENABLED", True)
    images[".png"] = RuntimeError("engine down")
    bucket.objects["notes.md"] = b"Changed notes."
    with monkeypatch.context() as broken:
        broken.setattr(incremental, "add_chunks", lambda *args, **kwargs: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            _sync(remote_world)
    images.clear()
    bucket.reads.clear()

    _sync(remote_world)

    assert IMAGE in bucket.reads
    assert _image_texts(remote_world) == {READ_IMAGE}


PHOTO, TORN = "photos/desk.png", "photos/torn.png"


@pytest.fixture
def photos(bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch) -> None:
    """A note, a photo OCR finds no text in and an image it fails on, on a server with OCR on."""
    monkeypatch.setattr(settings, "OCR_ENABLED", True)

    def read(reader: SimpleDirectoryReader, path: Path, **kwargs: Any) -> tuple[str, dict]:
        """Simulate the image parser: the bytes say what OCR makes of them."""
        data = path.read_bytes()
        if data == b"torn":
            raise RuntimeError("engine down")
        return ("" if data == b"photo" else READ_IMAGE), {}

    monkeypatch.setattr(SimpleDirectoryReader, "_read_file", read)
    bucket.objects.update({"notes.md": NOTES, PHOTO: b"photo"})


def test_a_photo_without_text_is_not_read_again_when_another_file_changes(
    remote_world: RemoteWorld, bucket: FakeBucket, photos: None,
) -> None:
    """Each read is a paid OCR request, and a bucket can hold thousands of photos."""
    remote_world.ingest("s3", S3_DATA)
    bucket.objects["notes.md"] = b"Changed notes."
    bucket.reads.clear()

    _sync(remote_world)

    assert bucket.reads == ["notes.md"]
    assert _skips(remote_world) == {PHOTO: incremental.NO_TEXT}
    assert _status(remote_world) == {"files": 1, "retained": 0}


def test_a_failing_image_alone_is_retried(
    remote_world: RemoteWorld, bucket: FakeBucket, photos: None,
) -> None:
    bucket.objects[TORN] = b"torn"
    remote_world.ingest("s3", S3_DATA)
    bucket.reads.clear()

    _sync(remote_world)

    assert bucket.reads == [TORN]
    assert _skips(remote_world) == {PHOTO: incremental.NO_TEXT}


@pytest.mark.parametrize("change", ["object", "settings"])
def test_a_photo_without_text_is_read_again_once_it_or_the_parse_settings_change(
    remote_world: RemoteWorld, bucket: FakeBucket, photos: None, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    remote_world.ingest("s3", S3_DATA)
    bucket.objects["notes.md"] = b"Changed notes."
    if change == "object":
        bucket.objects[PHOTO] = b"a sign"
    else:
        monkeypatch.setattr(worker, "_parse_settings_key", lambda config=None: "another engine")
    bucket.reads.clear()

    _sync(remote_world)

    assert PHOTO in bucket.reads
    assert _skips(remote_world) == ({} if change == "object" else {PHOTO: incremental.NO_TEXT})

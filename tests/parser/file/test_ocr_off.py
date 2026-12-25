"""OCR turned off for a source: files are read from their text layer, and scans and images are left out."""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from pathlib import Path
from typing import Dict
from unittest.mock import patch

import pytest

pytest.importorskip("pypdfium2")
pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from docsgpt.parser import parse_cache  # noqa: E402
from docsgpt.parser.file import bulk  # noqa: E402
from docsgpt.parser.file import ocr_parser as op  # noqa: E402
from docsgpt.parser.file import ocr_usage  # noqa: E402
from docsgpt.parser.file.base_parser import BaseParser, DocumentParseError, NoTextLayerError  # noqa: E402
from docsgpt.parser.file.bulk import SimpleDirectoryReader  # noqa: E402
from docsgpt.quotas.payer import billed_to  # noqa: E402
from tests.parser.file.test_deepseek_ocr_api import _image_pdf  # noqa: E402
from tests.parser.file.test_ocr_budget import _answer, _mixed_pdf  # noqa: E402
from tests.parser.file.test_ocr_parser import _text_pdf  # noqa: E402


@pytest.fixture
def ocr_deployment(monkeypatch):
    """A deployment with OCR on, through a hosted engine: the default parsers OCR scans and images."""
    pytest.importorskip("anydoc")
    from docsgpt.core.settings import settings

    monkeypatch.setattr(settings, "OCR_ENABLED", True)
    monkeypatch.setattr(settings, "OCR_BACKEND", "native")
    monkeypatch.setattr(settings, "OCR_ENGINE", "deepseek")
    monkeypatch.setattr(settings, "OCR_DEEPSEEK_PROVIDER", "novita")
    monkeypatch.setattr(settings, "OCR_DEEPSEEK_API_KEY", "key")
    monkeypatch.setattr(settings, "OCR_RENDER_DPI", 72)
    monkeypatch.setattr(settings, "DOC_PARSER_ENGINE", "anydoc")
    monkeypatch.setattr(bulk, "DEFAULT_FILE_EXTRACTOR", bulk.get_default_file_extractor(ocr_enabled=True))
    monkeypatch.setattr(bulk, "_text_only_extractor", None)
    return settings


def _folder(tmp_path: Path) -> Path:
    folder = tmp_path / "source"
    folder.mkdir()
    _image_pdf(folder / "scan.pdf", 2)
    _mixed_pdf(folder / "mixed.pdf", text_pages=2, scanned_pages=3)
    _text_pdf(folder / "text.pdf", pages=2, lines=8)
    Image.new("RGB", (60, 60), "white").save(folder / "photo.png")
    for leftover in ("text-part.pdf", "scan-part.pdf"):
        (folder / leftover).unlink(missing_ok=True)
    return folder


def _read(folder: Path, **kwargs) -> SimpleDirectoryReader:
    return SimpleDirectoryReader(input_dir=str(folder), file_metadata=lambda name: {}, **kwargs)


# ---------------------------------------------------------------------------
# The switch
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestOcrTurnedOff:
    def test_it_is_on_unless_a_parse_says_otherwise(self):
        assert ocr_usage.ocr_is_off() is False
        with ocr_usage.ocr_turned_off():
            assert ocr_usage.ocr_is_off() is True
            with ocr_usage.ocr_turned_off(False):
                assert ocr_usage.ocr_is_off() is False
            assert ocr_usage.ocr_is_off() is True
        assert ocr_usage.ocr_is_off() is False

    def test_an_engine_reached_anyway_is_refused(self):
        """Whatever parser a reader was given, no OCR request is sent for a source with OCR off."""
        with ocr_usage.ocr_turned_off():
            assert ocr_usage.ocr_refusal().reason == "off" == ocr_usage.standing_refusal().reason
            with pytest.raises(op.OcrRefusedError) as refused:
                ocr_usage.check_ocr_allowed()
        assert "turned off for this source" in str(refused.value)
        assert ocr_usage.ocr_refusal() is None

    def test_it_holds_whoever_pays_and_whatever_ocr_costs(self, monkeypatch):
        monkeypatch.setattr("docsgpt.core.ocr_models.ocr_is_free", lambda config=None: True)
        with billed_to("alice", kind="knowledge"), ocr_usage.ocr_turned_off():
            assert ocr_usage.ocr_refusal().reason == "off"

    def test_it_reaches_the_threads_a_parse_sends_its_pages_on(self):
        from concurrent.futures import ThreadPoolExecutor

        from docsgpt import tracing

        with ocr_usage.ocr_turned_off():
            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(tracing.wrap(ocr_usage.ocr_is_off)).result() is True


# ---------------------------------------------------------------------------
# The reader
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestReaderWithOcrOff:
    def test_no_ocr_engine_is_built_and_no_request_is_sent(self, ocr_deployment, tmp_path, monkeypatch):
        folder = _folder(tmp_path)

        def _never(*args, **kwargs):
            raise AssertionError("an OCR engine was built for a source with OCR off")

        monkeypatch.setattr(op, "build_native_ocr_engine", _never)
        monkeypatch.setattr(op, "DeepseekOcrEngine", _never)

        with patch("requests.post", return_value=_answer()) as post, ocr_usage.ocr_turned_off():
            docs = _read(folder).load_data()

        assert post.call_count == 0
        assert sorted(doc.extra_info["source"] for doc in docs) == ["mixed.pdf", "text.pdf"]

    def test_text_layer_pages_are_kept_and_the_scanned_ones_counted(self, ocr_deployment, tmp_path):
        folder = _folder(tmp_path)
        with patch("requests.post", return_value=_answer()), ocr_usage.ocr_turned_off():
            docs = {doc.extra_info["source"]: doc for doc in _read(folder).load_data()}

        mixed = docs["mixed.pdf"]
        assert "Hello text layer" in mixed.text
        assert (mixed.extra_info["ocr_refused"], mixed.extra_info["ocr_pages_refused"]) == ("off", 3)
        # A file that needs no OCR is read as always, and says nothing of it.
        whole = docs["text.pdf"]
        assert "Hello text layer" in whole.text and "ocr_refused" not in whole.extra_info

    def test_scans_and_images_are_left_out_not_failed(self, ocr_deployment, tmp_path):
        folder = _folder(tmp_path)
        reader = _read(folder)
        with patch("requests.post", return_value=_answer()), ocr_usage.ocr_turned_off():
            reader.load_data()

        assert reader.failed_files == []
        assert reader.ocr_refused == {
            str((folder / "scan.pdf").resolve()): "off",
            str((folder / "photo.png").resolve()): "off",
        }

    def test_the_same_folder_with_ocr_on_sends_requests(self, ocr_deployment, tmp_path):
        folder = _folder(tmp_path)
        reader = _read(folder)
        with patch("requests.post", return_value=_answer()) as post:
            docs = reader.load_data()

        # Two pages of the scan, three of the mixed file, and the image.
        assert post.call_count == 6
        assert sorted(doc.extra_info["source"] for doc in docs) == ["mixed.pdf", "photo.png", "scan.pdf", "text.pdf"]
        assert reader.ocr_refused == {} and all("ocr_refused" not in doc.extra_info for doc in docs)

    def test_the_run_counts_the_files(self, ocr_deployment, tmp_path):
        folder = _folder(tmp_path)
        with ocr_usage.tallied("source-1") as tally, ocr_usage.ocr_turned_off():
            _read(folder).load_data()
        assert tally.refused() == {"reason": "off", "files": 3}

    def test_nothing_but_scans_says_so(self, ocr_deployment, tmp_path):
        folder = tmp_path / "scans"
        folder.mkdir()
        _image_pdf(folder / "a.pdf", 1)
        _image_pdf(folder / "b.pdf", 1)
        reader = _read(folder)
        with ocr_usage.ocr_turned_off(), pytest.raises(op.OcrRefusedError, match="turned off for this source") as off:
            reader.load_data()
        assert off.value.reason == "off" and len(reader.ocr_refused) == 2 and reader.failed_files == []

    def test_what_was_read_without_ocr_is_cached_apart_from_what_was_read_with_it(self, ocr_deployment, tmp_path):
        """Turning OCR back on must parse the file again, not reuse its text layer."""
        on = bulk.get_default_file_extractor(ocr_enabled=True)[".pdf"]
        off = bulk.get_default_file_extractor(ocr_enabled=False)[".pdf"]
        assert parse_cache.parser_key(on) != parse_cache.parser_key(off)

    def test_a_reader_given_its_own_parsers_still_leaves_scans_out(self, tmp_path):
        class _Parser(BaseParser):
            def _init_parser(self) -> Dict:
                return {}

            def parse_file(self, file: Path, errors: str = "ignore") -> str:
                if Path(file).name == "scan.pdf":
                    raise NoTextLayerError("scan.pdf appears to be a scanned PDF (no text layer)")
                if Path(file).name == "broken.pdf":
                    raise DocumentParseError("not a PDF at all")
                return "text of " + Path(file).name

        for name in ("scan.pdf", "broken.pdf", "text.pdf"):
            (tmp_path / name).write_bytes(b"%PDF " + name.encode())
        Image.new("RGB", (20, 20)).save(tmp_path / "photo.jpg")
        parser = _Parser()
        reader = SimpleDirectoryReader(
            input_dir=str(tmp_path), file_extractor={".pdf": parser, ".jpg": parser}, file_metadata=lambda name: {},
        )

        with ocr_usage.ocr_turned_off():
            docs = reader.load_data()

        assert [doc.extra_info["source"] for doc in docs] == ["text.pdf"]
        assert sorted(Path(path).name for path in reader.ocr_refused) == ["photo.jpg", "scan.pdf"]
        # A file that is broken is still a failure: OCR being off explains nothing about it.
        assert [path.name for path, _ in reader.failed_files] == ["broken.pdf"]

    def test_with_ocr_on_a_scan_no_parser_reads_is_still_a_failure(self, tmp_path):
        class _Parser(BaseParser):
            def _init_parser(self) -> Dict:
                return {}

            def parse_file(self, file: Path, errors: str = "ignore") -> str:
                raise NoTextLayerError("scan.pdf appears to be a scanned PDF (no text layer)")

        (tmp_path / "scan.pdf").write_bytes(b"%PDF scan")
        (tmp_path / "text.md").write_text("# Notes")
        reader = SimpleDirectoryReader(
            input_dir=str(tmp_path), file_extractor={".pdf": _Parser()}, file_metadata=lambda name: {},
        )
        reader.load_data()
        assert [path.name for path, _ in reader.failed_files] == ["scan.pdf"] and reader.ocr_refused == {}


@pytest.mark.unit
def test_the_parse_settings_key_tells_ocr_off_from_auto():
    """A file that failed under one choice is tried again under the other."""
    assert parse_cache.settings_key() == parse_cache.settings_key(ocr="auto")
    assert parse_cache.settings_key(ocr="off") != parse_cache.settings_key()


# ---------------------------------------------------------------------------
# The pages an unfinished OCR parse recognised (``parse_cache.pages_key``)
# ---------------------------------------------------------------------------


@pytest.fixture
def stored_pages(pg_conn, monkeypatch):
    """The parse cache on, in the test's database, with the reader holding its lock."""
    from tests.parser.test_parse_cache import MemoryStorage

    @contextmanager
    def _use_pg_conn():
        yield pg_conn

    storage = MemoryStorage()
    monkeypatch.setattr(parse_cache, "db_session", _use_pg_conn)
    monkeypatch.setattr(parse_cache, "_storage", lambda: storage)
    monkeypatch.setattr(parse_cache.settings, "PARSE_CACHE_ENABLED", True)
    monkeypatch.setattr(parse_cache.settings, "POSTGRES_URI", "postgresql://test")
    monkeypatch.setattr(parse_cache.ParseLock, "acquire", lambda self: True)
    monkeypatch.setattr(parse_cache.ParseLock, "owned", lambda self: True)
    monkeypatch.setattr(parse_cache.ParseLock, "release", lambda self: None)
    return pg_conn


@pytest.mark.unit
class TestPagesKeptWhileOcrIsOff:
    """They are kept under the deployment's OCR settings alone: a source with OCR off neither reads nor writes them.

    So the pages a parse paid for before OCR was turned off are still there
    when it is turned back on, and only the others are sent.
    """

    def _scan(self, tmp_path: Path) -> tuple:
        folder = tmp_path / "source"
        folder.mkdir()
        _image_pdf(folder / "scan.pdf", 4)
        return folder, hashlib.sha256((folder / "scan.pdf").read_bytes()).hexdigest()

    def test_off_leaves_them_alone_and_back_on_sends_only_the_rest(self, ocr_deployment, stored_pages, tmp_path):
        folder, sha256 = self._scan(tmp_path)
        paid_for = {0: "page one, paid for", 1: "page two, paid for"}
        assert parse_cache.ParseCache("alice").store_pages(sha256, paid_for)

        reader = _read(folder, parse_cache_user="alice")
        with patch("requests.post", return_value=_answer()) as post, ocr_usage.ocr_turned_off():
            with pytest.raises(op.OcrRefusedError):
                reader.load_data()

        assert post.call_count == 0 and reader.ocr_refused == {str((folder / "scan.pdf").resolve()): "off"}
        assert parse_cache.ParseCache("alice").load_pages(sha256) == paid_for

        reader = _read(folder, parse_cache_user="alice")
        with patch("requests.post", return_value=_answer()) as post:
            (doc,) = reader.load_data()

        # Pages three and four: the first two were recognised before.
        assert post.call_count == 2
        assert "page one, paid for" in doc.text and "page two, paid for" in doc.text
        assert "ocr_refused" not in doc.extra_info
        # The file is whole now: stored as a parse, and the partial record is gone.
        assert parse_cache.ParseCache("alice").load_pages(sha256) == {}

    def test_a_parse_without_ocr_stores_no_pages_and_is_not_what_ocr_on_reuses(
        self, ocr_deployment, stored_pages, tmp_path,
    ):
        from sqlalchemy import text

        folder = tmp_path / "source"
        folder.mkdir()
        _mixed_pdf(folder / "mixed.pdf", text_pages=1, scanned_pages=2)
        for leftover in ("text-part.pdf", "scan-part.pdf"):
            (folder / leftover).unlink(missing_ok=True)

        def keys() -> list:
            return [row[0] for row in stored_pages.execute(text("SELECT parser_key FROM parsed_files"))]

        with patch("requests.post", return_value=_answer()) as post, ocr_usage.ocr_turned_off():
            (doc,) = _read(folder, parse_cache_user="alice").load_data()
        assert post.call_count == 0 and doc.extra_info["ocr_pages_refused"] == 2
        assert parse_cache.pages_key() not in keys()

        # Turned back on, the text-layer parse is not taken for the file's: its scanned pages are sent.
        with patch("requests.post", return_value=_answer()) as post:
            (doc,) = _read(folder, parse_cache_user="alice").load_data()
        assert post.call_count == 2 and "ocr_refused" not in doc.extra_info
        assert "recognised words on this page" in doc.text

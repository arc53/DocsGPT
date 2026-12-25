"""No balance, no OCR: a run at its payer's limit sends no OCR request, and its files keep what text they have."""

from __future__ import annotations

import datetime
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("pypdfium2")
pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from docsgpt.parser import parse_cache  # noqa: E402
from docsgpt.parser.file import ocr_parser as op  # noqa: E402
from docsgpt.parser.file import ocr_usage  # noqa: E402
from docsgpt.parser.file.base_parser import BaseParser, DocumentParseError  # noqa: E402
from docsgpt.parser.file.bulk import SimpleDirectoryReader  # noqa: E402
from docsgpt.quotas.payer import billed_to  # noqa: E402
from docsgpt.quotas.run_limits import RunLimitReached  # noqa: E402
from docsgpt.quotas.service import QuotaExceeded  # noqa: E402
from tests.parser.file.test_deepseek_ocr_api import _image_pdf  # noqa: E402
from tests.parser.file.test_ocr_parser import _text_pdf  # noqa: E402
from tests.parser.file.test_ocr_rate_limits import ScriptedEngine, _tagging_render  # noqa: E402


class _Limits:
    """A run's limits: lets ``allowed`` calls through, then stops the run for good, counting its queries."""

    def __init__(self, allowed: int = 0) -> None:
        self.allowed = allowed
        self.queries = 0
        self.reached: Optional[RunLimitReached] = None
        self._lock = threading.Lock()

    def check_call(self) -> None:
        # One at a time, so the counts a test asserts do not depend on thread timing.
        with self._lock:
            stop = self.reached
            if stop is not None:
                raise stop
            self.queries += 1
            if self.allowed <= 0:
                stop = RunLimitReached(QuotaExceeded(
                    user_id="alice", bucket="all", budget="cost", usage=5.0, limit=5.0, source="user",
                    source_id=None, resets_at=datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc),
                ))
                self.reached = stop
                raise stop
            self.allowed -= 1


@pytest.fixture
def hosted(monkeypatch):
    """A hosted DeepSeek-OCR endpoint, whose requests somebody has to pay for; no usage row is written."""
    from docsgpt.core.settings import settings

    monkeypatch.setattr(settings, "OCR_ENGINE", "deepseek")
    monkeypatch.setattr(settings, "OCR_DEEPSEEK_PROVIDER", "novita")
    monkeypatch.setattr(settings, "OCR_DEEPSEEK_API_KEY", "key")
    monkeypatch.setattr(settings, "OCR_RENDER_DPI", 72)

    @contextmanager
    def _no_db():
        yield MagicMock()

    monkeypatch.setattr(ocr_usage, "db_session", _no_db)
    return settings


def _answer(text: str = "recognised words on this page") -> MagicMock:
    response = MagicMock(status_code=200)
    response.json.return_value = {
        "choices": [{"message": {"content": text}}],
        "usage": {"prompt_tokens": 900, "completion_tokens": 100},
    }
    return response


def _mixed_pdf(path: Path, text_pages: int = 1, scanned_pages: int = 2) -> Path:
    """A PDF of ``text_pages`` pages with a text layer followed by ``scanned_pages`` scans."""
    import pypdfium2 as pdfium

    text = pdfium.PdfDocument(str(_text_pdf(path.with_name("text-part.pdf"), pages=text_pages)))
    scans = pdfium.PdfDocument(str(_image_pdf(path.with_name("scan-part.pdf"), pages=scanned_pages)))
    out = pdfium.PdfDocument.new()
    out.import_pages(text)
    out.import_pages(scans)
    out.save(str(path))
    for part in (text, scans, out):
        part.close()
    return path


# ---------------------------------------------------------------------------
# The check made before each request
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestOcrRefusal:
    def test_a_parse_outside_any_run_is_never_refused(self, hosted):
        assert ocr_usage.ocr_refusal() is None
        ocr_usage.check_ocr_allowed()

    def test_a_payer_with_no_limits_is_not_refused(self, hosted):
        with billed_to("alice", kind="knowledge"):
            assert ocr_usage.ocr_refusal() is None

    def test_a_payer_under_the_limit_is_checked_and_let_through(self, hosted):
        limits = _Limits(allowed=3)
        with billed_to("alice", kind="knowledge", limits=limits):
            assert ocr_usage.ocr_refusal() is None
        assert limits.queries == 1

    def test_a_payer_at_the_limit_is_refused_and_told_why(self, hosted):
        limits = _Limits()
        with billed_to("alice", kind="knowledge", limits=limits):
            refusal = ocr_usage.ocr_refusal()
            with pytest.raises(op.OcrRefusedError) as refused:
                ocr_usage.check_ocr_allowed()
        assert refusal.reason == "budget" == refused.value.reason
        assert "OCR was not run" in str(refused.value) and "Usage quota reached" in str(refused.value)
        assert isinstance(refused.value, DocumentParseError)

    def test_once_refused_nothing_is_asked_again(self, hosted):
        limits = _Limits()
        with billed_to("alice", kind="knowledge", limits=limits):
            for _ in range(20):
                assert ocr_usage.ocr_refusal().reason == "budget"
            assert ocr_usage.standing_refusal().reason == "budget"
        assert limits.queries == 1

    def test_a_standing_refusal_asks_nothing(self, hosted):
        limits = _Limits(allowed=5)
        with billed_to("alice", kind="knowledge", limits=limits):
            assert ocr_usage.standing_refusal() is None
        assert limits.queries == 0

    def test_a_run_nobody_pays_for_is_refused_on_a_hosted_engine(self, hosted):
        with billed_to(None, kind="knowledge"):
            refusal = ocr_usage.ocr_refusal()
            assert ocr_usage.standing_refusal().reason == "no_payer"
        assert refusal.reason == "no_payer" and "nobody" in refusal.message

    @pytest.mark.parametrize("provider", ["ollama", "vllm"])
    def test_a_run_nobody_pays_for_still_ocrs_on_the_operators_own_hardware(self, hosted, monkeypatch, provider):
        monkeypatch.setattr(hosted, "OCR_DEEPSEEK_PROVIDER", provider)
        with billed_to(None, kind="knowledge"):
            assert ocr_usage.ocr_refusal() is None

    @pytest.mark.parametrize("provider", ["ollama", "vllm"])
    def test_free_ocr_on_the_operators_own_hardware_is_never_held_to_a_balance(self, hosted, monkeypatch, provider):
        """A token quota at its limit must not stop OCR that costs nobody anything."""
        monkeypatch.setattr(hosted, "OCR_DEEPSEEK_PROVIDER", provider)
        limits = _Limits()
        with billed_to("alice", kind="knowledge", limits=limits):
            assert ocr_usage.ocr_refusal() is None and ocr_usage.standing_refusal() is None
            ocr_usage.check_ocr_allowed()
        assert limits.queries == 0 and limits.reached is None

    def test_a_run_already_stopped_still_ocrs_for_free(self, hosted, monkeypatch):
        monkeypatch.setattr(hosted, "OCR_DEEPSEEK_PROVIDER", "ollama")
        limits = _Limits()
        with billed_to("alice", kind="chat", limits=limits):
            with pytest.raises(RunLimitReached):
                limits.check_call()
            assert ocr_usage.standing_refusal() is None and ocr_usage.ocr_refusal() is None

    def test_an_operator_who_prices_their_own_gpu_is_still_gated(self, hosted, monkeypatch):
        monkeypatch.setattr(hosted, "OCR_DEEPSEEK_PROVIDER", "ollama")
        monkeypatch.setattr(hosted, "OCR_MODEL", "our-gpu/deepseek-ocr")
        limits = _Limits()
        with billed_to("alice", kind="knowledge", limits=limits):
            assert ocr_usage.ocr_refusal().reason == "budget"
        assert limits.queries == 1

    def test_priced_ocr_on_own_hardware_is_refused_for_a_run_nobody_pays_for(self, hosted, monkeypatch):
        """One rule for both gates: free OCR is never gated, priced OCR needs a payer and a balance."""
        monkeypatch.setattr(hosted, "OCR_DEEPSEEK_PROVIDER", "ollama")
        with billed_to(None, kind="knowledge"):
            assert ocr_usage.ocr_refusal() is None
        monkeypatch.setattr(hosted, "OCR_MODEL", "our-gpu/deepseek-ocr")
        with billed_to(None, kind="knowledge"):
            assert ocr_usage.ocr_refusal().reason == "no_payer"
            assert ocr_usage.standing_refusal().reason == "no_payer"

    def test_a_local_engine_is_free(self, hosted, monkeypatch):
        from docsgpt.core.ocr_models import ocr_is_free

        monkeypatch.setattr(hosted, "OCR_ENGINE", "tesseract")
        assert ocr_is_free() is True
        with billed_to(None, kind="knowledge"):
            assert ocr_usage.ocr_refusal() is None
        monkeypatch.setattr(hosted, "OCR_ENGINE", "deepseek")
        assert ocr_is_free() is False

    def test_a_limit_check_that_fails_lets_the_request_through(self, hosted):
        limits = MagicMock(reached=None)
        limits.check_call.side_effect = RuntimeError("the database is down")
        with billed_to("alice", kind="knowledge", limits=limits):
            assert ocr_usage.ocr_refusal() is None


@pytest.mark.unit
class TestTheEngineAsksFirst:
    def test_no_request_is_sent_for_a_payer_at_the_limit(self, hosted):
        engine = op.DeepseekOcrEngine()
        with patch("requests.post", return_value=_answer()) as post:
            with billed_to("alice", kind="knowledge", limits=_Limits()):
                with pytest.raises(op.OcrRefusedError):
                    engine.ocr_image(Image.new("RGB", (8, 8)))
        assert post.call_count == 0 and engine.usage()["requests"] == 0

    def test_a_payer_under_the_limit_is_unaffected(self, hosted):
        engine = op.DeepseekOcrEngine()
        with patch("requests.post", return_value=_answer()) as post:
            with billed_to("alice", kind="knowledge", limits=_Limits(allowed=2)):
                assert engine.ocr_image(Image.new("RGB", (8, 8))) == "recognised words on this page"
        assert post.call_count == 1

    def test_the_request_that_crosses_the_limit_completes_and_the_next_is_refused(self, hosted):
        engine = op.DeepseekOcrEngine()
        limits = _Limits(allowed=2)
        with patch("requests.post", return_value=_answer()) as post:
            with billed_to("alice", kind="knowledge", limits=limits):
                engine.ocr_image(Image.new("RGB", (8, 8)))
                engine.ocr_image(Image.new("RGB", (8, 8)))
                for _ in range(3):
                    with pytest.raises(op.OcrRefusedError):
                        engine.ocr_image(Image.new("RGB", (8, 8)))
        assert post.call_count == 2 and limits.queries == 3

    def test_a_token_quota_at_its_limit_and_local_ollama_still_ocrs(self, hosted, monkeypatch):
        monkeypatch.setattr(hosted, "OCR_DEEPSEEK_PROVIDER", "ollama")
        monkeypatch.setattr(hosted, "OCR_DEEPSEEK_API_KEY", None)
        engine = op.DeepseekOcrEngine()
        limits = _Limits()
        with patch("requests.post", return_value=_answer()) as post:
            with billed_to("alice", kind="knowledge", limits=limits):
                for _ in range(3):
                    assert engine.ocr_image(Image.new("RGB", (8, 8))) == "recognised words on this page"
        assert post.call_count == 3 and limits.queries == 0

    def test_nobody_to_pay_sends_nothing(self, hosted):
        engine = op.DeepseekOcrEngine()
        with patch("requests.post", return_value=_answer()) as post:
            with billed_to(None, kind="knowledge"), pytest.raises(op.OcrRefusedError) as refused:
                engine.ocr_image(Image.new("RGB", (8, 8)))
        assert post.call_count == 0 and refused.value.reason == "no_payer"

    def test_a_refusal_stops_the_pages_not_yet_sent(self, hosted):
        engine = ScriptedEngine(fail={1: op.OcrRefusedError("budget", "OCR was not run: quota")})
        failures: Dict[int, BaseException] = {}
        images = [(index, Image.new("RGB", (8, 8))) for index in range(6)]
        for index, image in images:
            image.info["page"] = index

        texts = op.ocr_images(engine, iter(images), failures=failures)

        assert engine.sent == [0, 1] and list(texts) == [0]
        assert isinstance(failures[1], op.OcrRefusedError)

    def test_pages_in_flight_are_the_whole_overrun(self, hosted, monkeypatch):
        """With requests sent several at a time, a refusal lets those under way finish and sends no more."""
        engine = op.DeepseekOcrEngine()
        engine.concurrency = 4
        limits = _Limits(allowed=3)
        failures: Dict[int, BaseException] = {}
        offered: List[int] = []

        def _pages():
            for index in range(200):
                offered.append(index)
                yield index, Image.new("RGB", (8, 8))

        with patch("requests.post", return_value=_answer()) as post:
            with billed_to("alice", kind="knowledge", limits=limits):
                texts = op.ocr_images(engine, _pages(), failures=failures)
        assert post.call_count == 3 and len(texts) == 3 and limits.queries == 4
        # Of 200 pages, only those the pool had taken in were even rendered.
        assert len(offered) <= 3 + engine.concurrency * 2


# ---------------------------------------------------------------------------
# What a refused file keeps
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestPdfParserWhenRefused:
    def test_an_image_only_file_is_refused_whole(self, hosted, tmp_path):
        pdf = _image_pdf(tmp_path / "scan.pdf", pages=3)
        parser = op.NativeOcrPdfParser(engine=op.DeepseekOcrEngine())
        with patch("requests.post", return_value=_answer()) as post:
            with billed_to("alice", kind="knowledge", limits=_Limits()):
                with pytest.raises(op.OcrRefusedError) as refused:
                    parser.parse_file(pdf)
        assert post.call_count == 0 and refused.value.reason == "budget"

    def test_a_file_with_a_text_layer_keeps_it(self, hosted, tmp_path):
        pdf = _mixed_pdf(tmp_path / "mixed.pdf", text_pages=2, scanned_pages=3)
        parser = op.NativeOcrPdfParser(engine=op.DeepseekOcrEngine())
        with patch("requests.post", return_value=_answer()) as post:
            with billed_to("alice", kind="knowledge", limits=_Limits()):
                content = parser.parse_file(pdf)
        assert post.call_count == 0
        assert "page 1" in content and "page 2" in content
        metadata = parser.get_file_metadata(pdf)
        assert metadata["ocr_refused"] == "budget" and metadata["ocr_pages_refused"] == 3
        assert metadata["ocr_pages"] == 0 and metadata["pdf_pages"] == 5

    def test_a_text_page_after_the_refused_scan_is_still_read(self, hosted, tmp_path):
        import pypdfium2 as pdfium

        scan = pdfium.PdfDocument(str(_image_pdf(tmp_path / "scan-part.pdf", 1)))
        text = pdfium.PdfDocument(str(_text_pdf(tmp_path / "text-part.pdf", pages=1, text="Closing remarks here.")))
        out = pdfium.PdfDocument.new()
        out.import_pages(scan)
        out.import_pages(text)
        out.save(str(tmp_path / "scan-first.pdf"))
        parser = op.NativeOcrPdfParser(engine=op.DeepseekOcrEngine())
        with patch("requests.post", return_value=_answer()):
            with billed_to("alice", kind="knowledge", limits=_Limits()):
                content = parser.parse_file(tmp_path / "scan-first.pdf")
        assert "Closing remarks here." in content

    def test_refused_part_way_the_pages_already_recognised_are_kept(self, hosted, tmp_path, monkeypatch):
        pdf = _image_pdf(tmp_path / "scan.pdf", pages=4)
        monkeypatch.setattr(op, "_render_page", _tagging_render({0, 1, 2, 3}))
        engine = ScriptedEngine(fail={2: op.OcrRefusedError("budget", "OCR was not run: quota")})
        parser = op.NativeOcrPdfParser(engine=engine)

        content = parser.parse_file(pdf)

        assert engine.sent == [0, 1, 2]
        assert content.strip() == "page 0 recognised words\n\npage 1 recognised words"
        metadata = parser.get_file_metadata(pdf)
        assert (metadata["ocr_pages"], metadata["ocr_pages_refused"], metadata["ocr_refused"]) == (2, 2, "budget")

    def test_a_later_parse_in_the_same_worker_sends_only_the_missing_pages(self, hosted, tmp_path, monkeypatch):
        pdf = _image_pdf(tmp_path / "scan.pdf", pages=3)
        monkeypatch.setattr(op, "_render_page", _tagging_render({0, 1, 2}))
        engine = ScriptedEngine(fail={1: op.OcrRefusedError("budget", "OCR was not run: quota")})
        parser = op.NativeOcrPdfParser(engine=engine)
        parser.parse_file(pdf)
        engine.sent.clear()
        monkeypatch.setattr(op, "_render_page", _tagging_render({1, 2}))

        content = parser.parse_file(pdf)

        assert engine.sent == [1, 2] and "ocr_refused" not in parser.get_file_metadata(pdf)
        assert content == "\n\n".join(f"page {i} recognised words" for i in range(3))

    def test_after_a_refusal_the_next_file_renders_and_sends_nothing(self, hosted, tmp_path, monkeypatch):
        first = _image_pdf(tmp_path / "a.pdf", pages=2)
        second = _mixed_pdf(tmp_path / "b.pdf", text_pages=1, scanned_pages=2)
        rendered: List[int] = []
        real = op._render_page

        def _render(page, dpi):
            rendered.append(1)
            return real(page, dpi)

        monkeypatch.setattr(op, "_render_page", _render)
        parser = op.NativeOcrPdfParser(engine=op.DeepseekOcrEngine())
        limits = _Limits()
        with patch("requests.post", return_value=_answer()) as post:
            with billed_to("alice", kind="knowledge", limits=limits):
                with pytest.raises(op.OcrRefusedError):
                    parser.parse_file(first)
                rendered.clear()
                content = parser.parse_file(second)
        assert post.call_count == 0 and rendered == [] and limits.queries == 1
        assert "page 1" in content and parser.get_file_metadata(second)["ocr_pages_refused"] == 2

    def test_a_scanned_page_of_a_mixed_file_is_skipped_not_failed(self, hosted, tmp_path):
        pdf = _mixed_pdf(tmp_path / "mixed.pdf", text_pages=1, scanned_pages=2)
        parser = op.NativeOcrPdfParser(engine=op.DeepseekOcrEngine())
        with patch("requests.post", return_value=_answer()):
            with billed_to("alice", kind="knowledge", limits=_Limits()):
                texts = parser.ocr_pages(pdf, [1, 2], skip_failed=True)
        assert texts == {} and parser.last_ocr_failed_pages == 0
        assert parser.last_ocr_refused == ("budget", 2)


@pytest.mark.unit
class TestImageParserWhenRefused:
    def test_an_image_is_refused(self, hosted, tmp_path):
        path = tmp_path / "photo.png"
        Image.new("RGB", (40, 40), "white").save(path)
        parser = op.NativeOcrImageParser(engine=op.DeepseekOcrEngine())
        with patch("requests.post", return_value=_answer()) as post:
            with billed_to("alice", kind="chat", limits=_Limits()), pytest.raises(op.OcrRefusedError):
                parser.parse_file(path)
        assert post.call_count == 0


@pytest.mark.unit
class TestAnydocMixedDocumentWhenRefused:
    def _parser(self, monkeypatch, texts, refused):
        from docsgpt.parser.file import anydoc_parser as ap

        class Fallback(BaseParser):
            ocr_enabled = True
            batch_ocr_pages = True
            last_ocr_usage: Dict = {}
            last_ocr_refused = refused

            def _init_parser(self):
                return {}

            def parse_file(self, file, errors="ignore"):
                return ""

            def ocr_pages(self, path, indices, skip_failed=False):
                return dict(texts)

        monkeypatch.setattr(op, "scanned_page_indices", lambda path: [1, 2])
        return ap.AnydocParser(fallback_parser=Fallback())

    def test_pages_ocr_was_refused_for_are_marked_refused_not_failed(self, monkeypatch, tmp_path):
        parser = self._parser(monkeypatch, {1: "page two words"}, ("budget", 1))
        path = tmp_path / "mixed.pdf"

        content = parser._ocr_scanned_pages(path, "text page")

        metadata = parser.get_file_metadata(path)
        assert "page two words" in content and "ocr_pages_failed" not in metadata
        assert (metadata["ocr_refused"], metadata["ocr_pages_refused"]) == ("budget", 1)

    def test_nothing_refused_sets_no_key(self, monkeypatch, tmp_path):
        parser = self._parser(monkeypatch, {1: "two", 2: "three"}, None)
        path = tmp_path / "mixed.pdf"
        parser._ocr_scanned_pages(path, "text page")
        assert "ocr_refused" not in parser.get_file_metadata(path)


# ---------------------------------------------------------------------------
# The reader: a refused file is left out, not failed
# ---------------------------------------------------------------------------


class _Refusing(BaseParser):
    """Stands in for an OCR parser: ``scans`` are refused whole, ``mixed`` keep their text layer."""

    def __init__(self, scans=(), mixed=()) -> None:
        super().__init__()
        self.scans, self.mixed = set(scans), set(mixed)
        self.parsed: List[str] = []
        self._last: Dict = {}

    def _init_parser(self) -> Dict:
        return {}

    def parse_file(self, file: Path, errors: str = "ignore") -> str:
        name = Path(file).name
        self.parsed.append(name)
        self._last = {}
        if name in self.scans:
            raise op.OcrRefusedError("budget", "OCR was not run: Usage quota reached ($5.00 of $5.00).")
        if name in self.mixed:
            self._last = {"ocr_refused": "budget", "ocr_pages_refused": 4, "ocr_pages": 0}
            return "the text layer of " + name
        return "all of " + name

    def get_file_metadata(self, file: Path) -> Dict:
        return dict(self._last)


def _reader(tmp_path, parser, names, **kwargs) -> SimpleDirectoryReader:
    for name in names:
        (tmp_path / name).write_bytes(b"%PDF " + name.encode())
    return SimpleDirectoryReader(
        input_dir=str(tmp_path), file_extractor={".pdf": parser}, file_metadata=lambda name: {}, **kwargs,
    )


@pytest.mark.unit
class TestReaderWhenOcrIsRefused:
    def test_a_refused_file_is_left_out_and_the_others_are_read(self, tmp_path):
        parser = _Refusing(scans={"b.pdf"})
        reader = _reader(tmp_path, parser, ["a.pdf", "b.pdf", "c.pdf"])

        docs = reader.load_data()

        assert [doc.extra_info["source"] for doc in docs] == ["a.pdf", "c.pdf"]
        assert reader.failed_files == []
        assert reader.ocr_refused == {str((tmp_path / "b.pdf").resolve()): "budget"}

    def test_a_file_that_kept_its_text_layer_is_indexed_and_marked(self, tmp_path):
        reader = _reader(tmp_path, _Refusing(mixed={"a.pdf"}), ["a.pdf"])
        (doc,) = reader.load_data()
        assert doc.text == "the text layer of a.pdf"
        assert doc.extra_info["ocr_refused"] == "budget" and doc.extra_info["ocr_pages_refused"] == 4
        assert reader.ocr_refused == {}

    def test_nothing_to_index_at_all_raises_the_refusal(self, tmp_path):
        reader = _reader(tmp_path, _Refusing(scans={"a.pdf", "b.pdf"}), ["a.pdf", "b.pdf"])
        with pytest.raises(op.OcrRefusedError, match="Usage quota reached"):
            reader.load_data()
        assert len(reader.ocr_refused) == 2 and reader.failed_files == []

    def test_a_partly_read_file_is_never_stored_as_a_whole_parse(self, tmp_path, monkeypatch):
        stored = []
        monkeypatch.setattr(parse_cache, "cache_enabled", lambda: True)
        monkeypatch.setattr(parse_cache.ParseCache, "lookup", lambda self, sha, parser: None)
        real_store = parse_cache.ParseCache.store

        def _store(self, sha, parser, content, metadata):
            # The real refusal, without a database: a kept parse would go on to write one.
            assert metadata.get("ocr_pages_refused"), "a whole parse reached the database in a unit test"
            stored.append(real_store(self, sha, parser, content, metadata))
            return stored[-1]

        monkeypatch.setattr(parse_cache.ParseCache, "store", _store)
        reader = _reader(tmp_path, _Refusing(mixed={"a.pdf"}), ["a.pdf"], parse_cache_user="alice")

        reader.load_data()

        assert stored == [False]


# ---------------------------------------------------------------------------
# Across runs: a file larger than one period's allowance is finished, not restarted
# ---------------------------------------------------------------------------


@pytest.fixture
def stored_pages(pg_conn, monkeypatch):
    """The parse cache on, in the test's database, with the reader holding its lock."""
    from tests.parser.test_parse_cache import MemoryStorage

    @contextmanager
    def _use_pg_conn():
        yield pg_conn

    from docsgpt.core.settings import settings

    storage = MemoryStorage()
    monkeypatch.setattr(parse_cache, "db_session", _use_pg_conn)
    monkeypatch.setattr(parse_cache, "_storage", lambda: storage)
    monkeypatch.setattr(settings, "PARSE_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "POSTGRES_URI", "postgresql://test")
    monkeypatch.setattr(settings, "OCR_RENDER_DPI", 72)
    monkeypatch.setattr(parse_cache.ParseLock, "acquire", lambda self: True)
    monkeypatch.setattr(parse_cache.ParseLock, "owned", lambda self: True)
    monkeypatch.setattr(parse_cache.ParseLock, "release", lambda self: None)
    return pg_conn


def _run(tmp_path, name: str, engine, user: str = "alice"):
    """One task's parse: its own download directory, its own parser and reader."""
    import shutil

    folder = tmp_path / name
    folder.mkdir()
    shutil.copy(tmp_path / "scan.pdf", folder / "scan.pdf")
    parser = op.NativeOcrPdfParser(engine=engine)
    reader = SimpleDirectoryReader(
        input_dir=str(folder), file_extractor={".pdf": parser}, file_metadata=lambda name: {},
        parse_cache_user=user,
    )
    return reader, parser


@pytest.mark.unit
class TestResumeAcrossRuns:
    def _refused(self):
        return op.OcrRefusedError("budget", "OCR was not run: Usage quota reached.")

    def test_a_file_refused_at_page_n_sends_only_the_rest_in_the_next_run(self, stored_pages, tmp_path, monkeypatch):
        _image_pdf(tmp_path / "scan.pdf", 6)
        monkeypatch.setattr(op, "_render_page", _tagging_render(range(6)))
        first = ScriptedEngine(fail={3: self._refused()})
        reader, _ = _run(tmp_path, "task-1", first)

        (doc,) = reader.load_data()

        assert first.sent == [0, 1, 2, 3]
        assert doc.extra_info["ocr_refused"] == "budget" and doc.extra_info["ocr_pages_refused"] == 3

        # Another task, another download directory, another parser: only pages 4 to 6 are sent.
        monkeypatch.setattr(op, "_render_page", _tagging_render({3, 4, 5}))
        second = ScriptedEngine()
        reader, parser = _run(tmp_path, "task-2", second)

        (doc,) = reader.load_data()

        assert second.sent == [3, 4, 5]
        assert doc.text == "\n\n".join(f"page {i} recognised words" for i in range(6))
        assert "ocr_refused" not in doc.extra_info and doc.extra_info["ocr_pages"] == 6

    def test_period_after_period_the_file_gets_done(self, stored_pages, tmp_path, monkeypatch):
        """An allowance of two pages a period and a six-page scan: three periods, each page paid for once."""
        _image_pdf(tmp_path / "scan.pdf", 6)
        monkeypatch.setattr(op, "_render_page", _tagging_render(range(6)))
        sent: List[int] = []
        for period, stop_at in enumerate([2, 4, None]):
            engine = ScriptedEngine(fail={stop_at: self._refused()} if stop_at is not None else None)
            reader, _ = _run(tmp_path, f"period-{period}", engine)
            (doc,) = reader.load_data()
            sent.extend(index for index in engine.sent if index != stop_at)

        assert sorted(sent) == [0, 1, 2, 3, 4, 5]
        assert "ocr_refused" not in doc.extra_info

    def test_once_whole_it_is_a_cache_hit_and_the_partial_record_is_gone(self, stored_pages, tmp_path, monkeypatch):
        from sqlalchemy import text

        _image_pdf(tmp_path / "scan.pdf", 3)
        monkeypatch.setattr(op, "_render_page", _tagging_render(range(3)))
        reader, _ = _run(tmp_path, "task-1", ScriptedEngine(fail={1: self._refused()}))
        reader.load_data()
        assert stored_pages.execute(text("SELECT count(*) FROM parsed_files")).scalar() == 1
        reader, _ = _run(tmp_path, "task-2", ScriptedEngine())
        reader.load_data()

        # One row: the whole parse. A third run sends nothing at all.
        assert stored_pages.execute(text("SELECT count(*) FROM parsed_files")).scalar() == 1
        third = ScriptedEngine()
        reader, _ = _run(tmp_path, "task-3", third)
        (doc,) = reader.load_data()
        assert third.sent == [] and reader.cache_hits == 1 and "page 2 recognised words" in doc.text

    def test_a_rate_limited_file_resumes_too(self, stored_pages, tmp_path, monkeypatch):
        from docsgpt.parser.file import bulk

        monkeypatch.setattr(bulk, "_sleep", lambda seconds: None)
        _image_pdf(tmp_path / "scan.pdf", 4)
        monkeypatch.setattr(op, "_render_page", _tagging_render(range(4)))
        # Rate limited on the first try and again on the reader's retry.
        first = ScriptedEngine(fail={2: op.OcrRateLimitedError("rate limited")})
        reader, parser = _run(tmp_path, "task-1", first)
        first_retry_fail = {2: op.OcrRateLimitedError("still rate limited")}
        original = first.ocr_image

        def _ocr(image):
            if not first.fail and first_retry_fail and image.info["page"] == 2:
                first.fail.update(first_retry_fail)
                first_retry_fail.clear()
            return original(image)

        first.ocr_image = _ocr
        with pytest.raises(DocumentParseError):
            reader.load_data()

        monkeypatch.setattr(op, "_render_page", _tagging_render({2, 3}))
        second = ScriptedEngine()
        reader, _ = _run(tmp_path, "task-2", second)
        reader.load_data()
        assert second.sent == [2, 3]

    def test_another_users_identical_file_starts_from_page_one(self, stored_pages, tmp_path, monkeypatch):
        _image_pdf(tmp_path / "scan.pdf", 3)
        monkeypatch.setattr(op, "_render_page", _tagging_render(range(3)))
        reader, _ = _run(tmp_path, "task-1", ScriptedEngine(fail={1: self._refused()}))
        reader.load_data()

        other = ScriptedEngine()
        reader, _ = _run(tmp_path, "task-2", other, user="bob")
        reader.load_data()
        assert other.sent == [0, 1, 2]

    def test_without_a_cache_the_parse_is_as_before(self, tmp_path, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "OCR_RENDER_DPI", 72)
        monkeypatch.setattr(settings, "PARSE_CACHE_ENABLED", False)
        _image_pdf(tmp_path / "scan.pdf", 3)
        monkeypatch.setattr(op, "_render_page", _tagging_render(range(3)))
        reader, _ = _run(tmp_path, "task-1", ScriptedEngine(fail={1: self._refused()}))
        reader.load_data()
        again = ScriptedEngine()
        reader, _ = _run(tmp_path, "task-2", again)
        reader.load_data()
        assert again.sent == [0, 1, 2]

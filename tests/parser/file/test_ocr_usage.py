"""Every billed OCR request is priced, written as a usage row for the run's payer, and totalled."""

from __future__ import annotations

import logging
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from textwrap import dedent
from typing import Dict, List, Union
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image
from sqlalchemy import text

from docsgpt import pricing
from docsgpt.core.model_registry import ModelRegistry
from docsgpt.core.settings import Settings, settings
from docsgpt.parser import parse_cache
from docsgpt.parser.file import ocr_parser, ocr_usage
from docsgpt.parser.file.base_parser import BaseParser
from docsgpt.parser.file.bulk import SimpleDirectoryReader
from docsgpt.quotas.payer import billed_to

TEAM = "11111111-1111-4111-8111-111111111111"
NOVITA_OCR = "novita/deepseek/deepseek-ocr-2"


@pytest.fixture
def ocr_catalog(tmp_path, monkeypatch):
    """A registry holding a per-page model, a per-token one and one without a rate."""
    catalog = tmp_path / "models"
    catalog.mkdir()
    (catalog / "ocr.yaml").write_text(dedent("""
        provider: ocr
        models:
          - id: per-page
            cost_per_page: 0.004
          - id: no-price
    """))
    for name in Settings.model_fields:
        monkeypatch.delenv(name, raising=False)
    configured = Settings(_env_file=None, MODELS_CONFIG_DIR=str(catalog))
    monkeypatch.setattr("docsgpt.core.settings.settings", configured)
    monkeypatch.setattr(pricing, "settings", configured)
    ModelRegistry.reset()
    yield configured
    ModelRegistry.reset()


@pytest.fixture
def usage_db(pg_conn, monkeypatch):
    """Usage rows land in the test's transaction."""

    @contextmanager
    def _use_pg_conn():
        yield pg_conn

    monkeypatch.setattr(ocr_usage, "db_session", _use_pg_conn)
    return pg_conn


def _rows(conn) -> List[dict]:
    result = conn.execute(text(
        "SELECT user_id, source, model_id, prompt_tokens, generated_tokens, cost, billed_pages, run_kind, "
        "team_id::text AS team_id, request_id, agent_id, api_key FROM token_usage ORDER BY id"
    ))
    return [dict(row._mapping) for row in result]


@pytest.mark.unit
class TestRecordOcrRequest:
    def test_a_batch_of_pages_is_one_row_at_the_per_page_rate(self, ocr_catalog, usage_db):
        with billed_to("alice", kind="knowledge", team_id=TEAM) as run:
            cost = ocr_usage.record_ocr_request("per-page", pages=30)

        assert cost == pytest.approx(0.12)
        (row,) = _rows(usage_db)
        assert row["billed_pages"] == 30 and float(row["cost"]) == pytest.approx(0.12)
        assert (row["user_id"], row["run_kind"], row["team_id"]) == ("alice", "knowledge", TEAM)
        assert (row["source"], row["model_id"]) == ("ocr", "per-page")
        # A page-billed engine reports no tokens, so token budgets keep meaning tokens.
        assert (row["prompt_tokens"], row["generated_tokens"]) == (0, 0)
        assert row["request_id"] == run.request_id
        assert row["agent_id"] is None and row["api_key"] is None

    def test_a_token_billed_request_prices_its_tokens(self, ocr_catalog, usage_db):
        with billed_to("alice", kind="chat"):
            cost = ocr_usage.record_ocr_request(NOVITA_OCR, pages=1, prompt_tokens=950, generated_tokens=400)

        assert cost == pytest.approx(1350 * 0.03 / 1_000_000)
        (row,) = _rows(usage_db)
        assert (row["prompt_tokens"], row["generated_tokens"], row["billed_pages"]) == (950, 400, 1)
        assert float(row["cost"]) == pytest.approx(cost) and row["run_kind"] == "chat" and row["team_id"] is None

    def test_every_request_of_a_run_shares_its_request_id(self, ocr_catalog, usage_db):
        with billed_to("alice", kind="knowledge"):
            for _ in range(3):
                ocr_usage.record_ocr_request("per-page", pages=1)
        assert len({row["request_id"] for row in _rows(usage_db)}) == 1

    def test_a_model_without_a_rate_is_recorded_at_cost_zero(self, ocr_catalog, usage_db):
        with billed_to("alice", kind="knowledge"):
            assert ocr_usage.record_ocr_request("no-price", pages=4, prompt_tokens=100) == 0.0
        (row,) = _rows(usage_db)
        assert float(row["cost"]) == 0.0 and row["billed_pages"] == 4 and row["prompt_tokens"] == 100

    def test_outside_any_billing_nothing_is_written(self, ocr_catalog, usage_db):
        assert ocr_usage.record_ocr_request("per-page", pages=2) == pytest.approx(0.008)
        assert _rows(usage_db) == []

    def test_a_run_nobody_pays_for_writes_nothing(self, ocr_catalog, usage_db):
        with billed_to(None, kind="knowledge"):
            ocr_usage.record_ocr_request("per-page", pages=2)
        assert _rows(usage_db) == []

    def test_a_teams_principal_is_never_billed(self, ocr_catalog, usage_db, caplog):
        from docsgpt.workspaces.principal import principal_id

        with caplog.at_level(logging.ERROR, logger="docsgpt.parser.file.ocr_usage"):
            with billed_to(principal_id(TEAM), kind="knowledge"):
                ocr_usage.record_ocr_request("per-page", pages=2)
        assert _rows(usage_db) == []
        assert "principal_billed" in caplog.text

    def test_a_row_that_cannot_be_written_never_fails_the_parse(self, ocr_catalog, monkeypatch, caplog):
        @contextmanager
        def _broken():
            raise RuntimeError("database is down")
            yield  # pragma: no cover

        monkeypatch.setattr(ocr_usage, "db_session", _broken)
        with billed_to("alice", kind="knowledge"), ocr_usage.tallied() as tally:
            assert ocr_usage.record_ocr_request("per-page", pages=2) == pytest.approx(0.008)
        assert tally.pages == 2
        assert "OCR usage persist failed" in caplog.text


@pytest.mark.unit
class TestTally:
    def test_a_run_sums_its_requests(self, ocr_catalog, usage_db):
        with billed_to("alice", kind="knowledge"), ocr_usage.tallied("source-1") as tally:
            ocr_usage.record_ocr_request("per-page", pages=30)
            ocr_usage.record_ocr_request("per-page", pages=12)
            ocr_usage.record_ocr_request(NOVITA_OCR, pages=1, prompt_tokens=950, generated_tokens=400)
        assert tally.source_id == "source-1"
        assert tally.snapshot() == {
            "requests": 3, "pages": 43, "prompt_tokens": 950, "generated_tokens": 400,
            "cost_usd": pytest.approx(0.168 + 1350 * 0.03 / 1_000_000),
        }

    def test_nothing_is_tallied_outside_a_run(self, ocr_catalog):
        assert ocr_usage.current_tally() is None
        with ocr_usage.tallied() as tally:
            assert ocr_usage.current_tally() is tally
        assert ocr_usage.current_tally() is None
        ocr_usage.record_ocr_request("per-page", pages=3)
        assert tally.pages == 0

    def test_pages_sent_from_a_thread_pool_are_billed_and_totalled(self, ocr_catalog, monkeypatch):
        """``ocr_images`` sends pages on pool threads, which inherit no context of their own."""
        written: List[dict] = []
        threads = set()

        class _Repo:
            def __init__(self, conn) -> None:
                pass

            def insert(self, **row) -> None:
                threads.add(threading.get_ident())
                written.append(row)

        @contextmanager
        def _no_db():
            yield None

        monkeypatch.setattr(ocr_usage, "TokenUsageRepository", _Repo)
        monkeypatch.setattr(ocr_usage, "db_session", _no_db)

        class _Engine:
            name = "paged"
            concurrency = 4

            def ocr_image(self, image) -> str:
                ocr_usage.record_ocr_request("per-page", pages=1)
                return "text"

        with billed_to("alice", kind="knowledge", team_id=TEAM), ocr_usage.tallied() as tally:
            texts = ocr_parser.ocr_images(_Engine(), [(i, object()) for i in range(12)])

        assert len(texts) == 12 and tally.pages == 12
        assert threading.get_ident() not in threads
        assert {(row["user_id"], row["run_kind"], row["team_id"]) for row in written} == {("alice", "knowledge", TEAM)}
        assert len(written) == 12


def _answer(prompt_tokens: int, completion_tokens: int) -> MagicMock:
    response = MagicMock(status_code=200)
    response.json.return_value = {
        "choices": [{"message": {"content": "recognised text"}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }
    return response


@pytest.mark.unit
class TestDeepseekEngine:
    @pytest.fixture
    def novita(self, ocr_catalog, monkeypatch):
        monkeypatch.setattr(ocr_catalog, "OCR_ENGINE", "deepseek")
        monkeypatch.setattr(ocr_catalog, "OCR_DEEPSEEK_PROVIDER", "novita")
        monkeypatch.setattr(ocr_catalog, "OCR_DEEPSEEK_API_KEY", "key")
        return ocr_catalog

    def test_each_page_request_writes_a_priced_row(self, novita, usage_db):
        engine = ocr_parser.DeepseekOcrEngine()
        assert engine.registry_model_id == NOVITA_OCR
        with patch("requests.post", side_effect=[_answer(950, 400), _answer(940, 10)]):
            with billed_to("alice", kind="knowledge"), ocr_usage.tallied() as tally:
                engine.ocr_image(Image.new("RGB", (8, 8)))
                engine.ocr_image(Image.new("RGB", (8, 8)))

        first, second = _rows(usage_db)
        assert (first["model_id"], first["source"], first["billed_pages"]) == (NOVITA_OCR, "ocr", 1)
        assert (first["prompt_tokens"], first["generated_tokens"]) == (950, 400)
        assert float(first["cost"]) == pytest.approx(1350 * 0.03 / 1_000_000)
        assert float(second["cost"]) == pytest.approx(950 * 0.03 / 1_000_000)
        assert tally.pages == 2 and tally.requests == 2
        assert engine.cost_usd() == pytest.approx(2300 * 0.03 / 1_000_000)
        # The per-file counts the parser's metadata is built from are unchanged.
        assert engine.usage() == {"requests": 2, "prompt_tokens": 1890, "completion_tokens": 410}
        engine.reset_usage()
        assert engine.cost_usd() == 0.0

    def test_a_request_that_fails_writes_nothing(self, novita, usage_db, monkeypatch):
        monkeypatch.setattr(ocr_parser, "_sleep", lambda seconds: None)
        refused = MagicMock(status_code=401, text="bad key")
        engine = ocr_parser.DeepseekOcrEngine()
        with patch("requests.post", return_value=refused):
            with billed_to("alice", kind="knowledge"), pytest.raises(Exception):
                engine.ocr_image(Image.new("RGB", (8, 8)))
        assert _rows(usage_db) == []

    def test_ocr_model_names_the_entry_requests_are_recorded_under(self, novita, usage_db, monkeypatch):
        monkeypatch.setattr(novita, "OCR_MODEL", "per-page")
        engine = ocr_parser.DeepseekOcrEngine()
        assert engine.registry_model_id == "per-page"
        with patch("requests.post", return_value=_answer(950, 400)), billed_to("alice", kind="knowledge"):
            engine.ocr_image(Image.new("RGB", (8, 8)))
        (row,) = _rows(usage_db)
        assert row["model_id"] == "per-page" and float(row["cost"]) == pytest.approx(0.004)

    def test_a_local_server_is_recorded_at_no_cost(self, ocr_catalog, usage_db, monkeypatch):
        monkeypatch.setattr(ocr_catalog, "OCR_ENGINE", "deepseek")
        monkeypatch.setattr(ocr_catalog, "QUOTA_UNPRICED_RATE_PER_MILLION", [1.0, 2.0])
        engine = ocr_parser.DeepseekOcrEngine()
        assert engine.registry_model_id == "ollama/deepseek-ocr:3b"
        with patch("requests.post", return_value=_answer(950, 400)), billed_to("alice", kind="knowledge"):
            engine.ocr_image(Image.new("RGB", (8, 8)))
        (row,) = _rows(usage_db)
        assert float(row["cost"]) == 0.0 and row["billed_pages"] == 1 and row["prompt_tokens"] == 950

    def test_the_usage_line_names_the_payer_the_source_and_the_cost(self, novita, usage_db, caplog):
        engine = ocr_parser.DeepseekOcrEngine()
        with patch("requests.post", return_value=_answer(950, 400)):
            with billed_to("alice", kind="knowledge"), ocr_usage.tallied("source-9"):
                engine.ocr_image(Image.new("RGB", (8, 8)))
                with caplog.at_level(logging.INFO, logger="docsgpt.parser.file.ocr_parser"):
                    ocr_parser._log_usage("scan.pdf", engine, ocr_parser.usage_metadata(engine))
        (record,) = [r for r in caplog.records if r.getMessage().startswith("OCR of scan.pdf")]
        line = record.getMessage()
        assert "1 page(s) billed" in line and "cost_usd=0.000041" in line
        assert "user_id=alice" in line and "source_id=source-9" in line and line.endswith("cached=false")
        assert (record.user_id, record.source_id, record.ocr_cached) == ("alice", "source-9", False)
        assert record.cost_usd == pytest.approx(1350 * 0.03 / 1_000_000)


class _PagedParser(BaseParser):
    """Stands in for an OCR parser: each parse bills ``pages`` pages in one request."""

    def __init__(self, pages: int = 3) -> None:
        super().__init__()
        self.pages = pages
        self.parsed = 0

    def _init_parser(self) -> Dict:
        return {}

    def parse_file(self, file: Path, errors: str = "ignore") -> Union[str, List[str]]:
        self.parsed += 1
        ocr_usage.record_ocr_request("per-page", pages=self.pages)
        return "scanned text"

    def get_file_metadata(self, file: Path) -> Dict:
        return {"parse_engine": "paged", "pdf_pages": self.pages, "ocr_pages": self.pages}


@pytest.mark.unit
class TestParseCache:
    @pytest.fixture
    def cache(self, usage_db, monkeypatch):
        files: Dict[str, bytes] = {}
        store = MagicMock()
        store.save_file.side_effect = lambda data, path, **kw: files.__setitem__(path, data.read())
        monkeypatch.setattr(parse_cache, "_storage", lambda: store)

        @contextmanager
        def _use_pg_conn():
            yield usage_db

        monkeypatch.setattr(parse_cache, "db_session", _use_pg_conn)
        monkeypatch.setattr(settings, "PARSE_CACHE_ENABLED", True)
        monkeypatch.setattr(settings, "POSTGRES_URI", "postgresql://stub", raising=False)
        return usage_db

    def _read(self, folder: Path, parser: BaseParser) -> None:
        SimpleDirectoryReader(
            input_dir=str(folder), file_extractor={".pdf": parser}, parse_cache_user="alice",
        ).load_data()

    def test_a_cache_hit_bills_nothing(self, ocr_catalog, cache, tmp_path, caplog):
        for name in ("first", "second"):
            (tmp_path / name).mkdir()
            (tmp_path / name / "scan.pdf").write_bytes(b"%PDF the same scanned bytes")
        parser = _PagedParser(pages=3)

        with billed_to("alice", kind="knowledge"), ocr_usage.tallied("source-1") as first:
            self._read(tmp_path / "first", parser)
        with caplog.at_level(logging.INFO, logger="docsgpt.parser.file.ocr_usage"):
            with billed_to("alice", kind="knowledge"), ocr_usage.tallied("source-2") as second:
                self._read(tmp_path / "second", parser)

        assert parser.parsed == 1
        assert first.pages == 3 and second.snapshot()["requests"] == 0 and second.cost_usd == 0.0
        assert [row["billed_pages"] for row in _rows(cache)] == [3]
        (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("OCR of scan.pdf")]
        assert "cached, 3 page(s) reused" in line and "0 page(s) billed" in line
        assert "user_id=alice" in line and "source_id=source-2" in line and line.endswith("cached=true")

    def test_a_cached_parse_that_was_not_ocrd_logs_no_ocr_line(self, caplog):
        with caplog.at_level(logging.INFO, logger="docsgpt.parser.file.ocr_usage"):
            ocr_usage.log_cached_parse("notes.pdf", {"parse_engine": "pdfium", "pdf_pages": 4})
            ocr_usage.log_cached_parse("notes.pdf", None)
        assert caplog.records == []


def _at(day: int, month: int = 11) -> datetime:
    return datetime(2026, month, day, 12, tzinfo=timezone.utc)


@pytest.mark.unit
class TestSourceOcrTotals:
    @pytest.fixture(autouse=True)
    def _monthly(self, monkeypatch):
        monkeypatch.setattr(settings, "QUOTA_PERIOD", "month")

    def test_the_first_run_starts_the_periods_total(self):
        totals = ocr_usage.merge_source_ocr(None, {"pages": 1240, "cost_usd": 4.96}, _at(27))
        assert totals == {
            "pages": 1240, "cost_usd": 4.96, "last_run_at": _at(27).isoformat(),
            "period_start": datetime(2026, 11, 1, tzinfo=timezone.utc).isoformat(),
            "period_pages": 1240, "period_cost_usd": 4.96,
        }

    def test_runs_in_one_period_add_up_and_the_last_run_is_kept_apart(self):
        first = ocr_usage.merge_source_ocr(None, {"pages": 1000, "cost_usd": 4.0}, _at(3))
        second = ocr_usage.merge_source_ocr(first, {"pages": 240, "cost_usd": 0.96}, _at(27))
        assert (second["pages"], second["cost_usd"]) == (240, 0.96)
        assert (second["period_pages"], second["period_cost_usd"]) == (1240, 4.96)
        assert second["last_run_at"] == _at(27).isoformat()

    def test_a_new_period_starts_again(self):
        november = ocr_usage.merge_source_ocr(None, {"pages": 1000, "cost_usd": 4.0}, _at(27))
        december = ocr_usage.merge_source_ocr(november, {"pages": 10, "cost_usd": 0.04}, _at(2, month=12))
        assert (december["period_pages"], december["period_cost_usd"]) == (10, 0.04)
        assert december["period_start"] == datetime(2026, 12, 1, tzinfo=timezone.utc).isoformat()

    def test_the_period_follows_the_quota_window(self, monkeypatch):
        monkeypatch.setattr(settings, "QUOTA_PERIOD", "day")
        first = ocr_usage.merge_source_ocr(None, {"pages": 5, "cost_usd": 0.02}, _at(26))
        second = ocr_usage.merge_source_ocr(first, {"pages": 7, "cost_usd": 0.03}, _at(27))
        assert second["period_pages"] == 7

    def test_what_the_api_shows(self):
        stored = ocr_usage.merge_source_ocr(None, {"pages": 1240, "cost_usd": 4.96}, _at(27))
        assert ocr_usage.source_ocr_view(stored, _at(28)) == stored
        # Once the period is over its total reads zero; the last run is still shown.
        later = ocr_usage.source_ocr_view(stored, _at(5, month=12))
        assert (later["period_pages"], later["period_cost_usd"]) == (0, 0.0)
        assert (later["pages"], later["last_run_at"]) == (1240, _at(27).isoformat())
        assert later["period_start"] == datetime(2026, 12, 1, tzinfo=timezone.utc).isoformat()

    @pytest.mark.parametrize("stored", [None, {}, "x", {"pages": 3}])
    def test_a_source_never_billed_shows_nothing(self, stored):
        assert ocr_usage.source_ocr_view(stored) is None

    def test_a_garbled_total_reads_as_zero(self):
        stored = {"last_run_at": _at(27).isoformat(), "pages": "many", "period_start": "2026-11-01T00:00:00+00:00",
                  "period_pages": "lots"}
        view = ocr_usage.source_ocr_view(stored, _at(28))
        assert (view["pages"], view["period_pages"]) == (0, 0)
        assert ocr_usage.merge_source_ocr(stored, {"pages": 2, "cost_usd": 0.01}, _at(28))["period_pages"] == 2


def test_the_usage_source_name():
    assert ocr_usage.OCR_USAGE_SOURCE == "ocr"
    assert str(uuid.UUID(TEAM)) == TEAM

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
from docsgpt.quotas.run_limits import RunLimitReached, RunLimits
from docsgpt.storage.db.repositories.quota_policies import QuotaPoliciesRepository
from docsgpt.storage.db.repositories.token_usage import TokenUsageRepository

TEAM = "11111111-1111-4111-8111-111111111111"
NOVITA_OCR = "novita/deepseek/deepseek-ocr-2"
_LONG_AGO = datetime(2000, 1, 1, tzinfo=timezone.utc)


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

    @pytest.mark.parametrize("provider, model_id", [
        ("ollama", "ollama/deepseek-ocr:3b"), ("vllm", "vllm/deepseek-ai/DeepSeek-OCR"),
    ])
    def test_a_local_server_is_recorded_with_its_pages_at_no_cost_and_no_tokens(
        self, ocr_catalog, usage_db, monkeypatch, provider, model_id,
    ):
        """Free OCR spends nothing: not dollars, and not the tokens a token quota counts."""
        monkeypatch.setattr(ocr_catalog, "OCR_ENGINE", "deepseek")
        monkeypatch.setattr(ocr_catalog, "OCR_DEEPSEEK_PROVIDER", provider)
        monkeypatch.setattr(ocr_catalog, "QUOTA_UNPRICED_RATE_PER_MILLION", [1.0, 2.0])
        engine = ocr_parser.DeepseekOcrEngine()
        assert engine.registry_model_id == model_id
        with patch("requests.post", side_effect=[_answer(950, 400), _answer(940, 10)]):
            with billed_to("alice", kind="knowledge", team_id=TEAM), ocr_usage.tallied() as tally:
                engine.ocr_image(Image.new("RGB", (8, 8)))
                engine.ocr_image(Image.new("RGB", (8, 8)))

        rows = _rows(usage_db)
        assert [(row["source"], row["model_id"], row["billed_pages"]) for row in rows] == [("ocr", model_id, 1)] * 2
        assert [(row["user_id"], row["run_kind"], row["team_id"]) for row in rows] == [("alice", "knowledge", TEAM)] * 2
        assert [(row["prompt_tokens"], row["generated_tokens"]) for row in rows] == [(0, 0)] * 2
        assert [float(row["cost"]) for row in rows] == [0.0, 0.0]
        # The source's page totals are unchanged, and nothing was spent.
        assert (tally.requests, tally.pages, tally.cost_usd) == (2, 2, 0.0)
        # What the engine reported is still in the file's own counts (its metadata, its usage log line).
        assert engine.usage() == {"requests": 2, "prompt_tokens": 1890, "completion_tokens": 410}
        assert TokenUsageRepository(usage_db).usage_totals(user_id="alice", start=_LONG_AGO) == (0, 0.0)

    def test_a_local_server_given_a_price_records_its_tokens(self, ocr_catalog, usage_db, monkeypatch):
        """``OCR_MODEL`` puts a price on the operator's own GPU; its requests then count like a hosted engine's."""
        monkeypatch.setattr(ocr_catalog, "OCR_ENGINE", "deepseek")
        monkeypatch.setattr(ocr_catalog, "OCR_MODEL", NOVITA_OCR)
        engine = ocr_parser.DeepseekOcrEngine()
        with patch("requests.post", return_value=_answer(950, 400)), billed_to("alice", kind="knowledge"):
            engine.ocr_image(Image.new("RGB", (8, 8)))
        (row,) = _rows(usage_db)
        assert (row["prompt_tokens"], row["generated_tokens"], row["billed_pages"]) == (950, 400, 1)
        assert float(row["cost"]) == pytest.approx(1350 * 0.03 / 1_000_000)

    def test_the_usage_line_of_a_free_parse_keeps_the_tokens_the_engine_reported(
        self, ocr_catalog, usage_db, monkeypatch, caplog,
    ):
        """They size a local GPU's work; only the usage row leaves them out."""
        monkeypatch.setattr(ocr_catalog, "OCR_ENGINE", "deepseek")
        engine = ocr_parser.DeepseekOcrEngine()
        with patch("requests.post", return_value=_answer(950, 400)), billed_to("alice", kind="knowledge"):
            engine.ocr_image(Image.new("RGB", (8, 8)))
            with caplog.at_level(logging.INFO, logger="docsgpt.parser.file.ocr_parser"):
                ocr_parser._log_usage("scan.pdf", engine, ocr_parser.usage_metadata(engine))
        (record,) = [r for r in caplog.records if r.getMessage().startswith("OCR of scan.pdf")]
        line = record.getMessage()
        assert "950 prompt token(s), 400 completion token(s)" in line and "cost_usd=0.000000" in line
        assert ocr_parser.usage_metadata(engine)["ocr_prompt_tokens"] == 950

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


@pytest.mark.unit
class TestTokenQuota:
    """OCR on the operator's own hardware uses up none of a token quota; hosted OCR counts its tokens."""

    @pytest.fixture
    def quota(self, ocr_catalog, usage_db, monkeypatch):
        """Alice may spend 1000 tokens this month; each OCR page reports 1350."""

        @contextmanager
        def _use_pg_conn():
            yield usage_db

        monkeypatch.setattr("docsgpt.quotas.run_limits.db_readonly", _use_pg_conn)
        monkeypatch.setattr("docsgpt.quotas.run_limits.settings.QUOTA_PERIOD", "month")
        monkeypatch.setattr(ocr_catalog, "OCR_ENGINE", "deepseek")
        QuotaPoliciesRepository(usage_db).upsert(scope="user", subject_id="alice", bucket="all", token_limit=1000)
        return ocr_catalog

    def _ocr_a_big_scan(self, pages: int = 4) -> int:
        """OCR ``pages`` pages as an ingest alice pays for; returns the requests that were sent."""
        engine = ocr_parser.DeepseekOcrEngine()
        with patch("requests.post", return_value=_answer(950, 400)) as post:
            with billed_to("alice", kind="knowledge", limits=RunLimits.start("alice", bucket="direct")):
                for _ in range(pages):
                    try:
                        engine.ocr_image(Image.new("RGB", (8, 8)))
                    except ocr_parser.OcrRefusedError:
                        break
        return post.call_count

    def test_local_ocr_leaves_the_quota_for_chat(self, quota, usage_db):
        assert self._ocr_a_big_scan(pages=4) == 4

        rows = _rows(usage_db)
        assert [row["billed_pages"] for row in rows] == [1, 1, 1, 1]
        assert sum(row["prompt_tokens"] + row["generated_tokens"] for row in rows) == 0
        # The next chat call of hers is let through: 5400 tokens of OCR were never counted.
        RunLimits.start("alice", bucket="direct").check_call()

    def test_hosted_ocr_counts_its_tokens(self, quota, usage_db, monkeypatch):
        monkeypatch.setattr(quota, "OCR_DEEPSEEK_PROVIDER", "novita")
        monkeypatch.setattr(quota, "OCR_DEEPSEEK_API_KEY", "key")

        # The first page crosses the 1000 tokens; the second is never sent.
        assert self._ocr_a_big_scan(pages=4) == 1

        (row,) = _rows(usage_db)
        assert (row["prompt_tokens"], row["generated_tokens"], row["model_id"]) == (950, 400, NOVITA_OCR)
        with pytest.raises(RunLimitReached) as stopped:
            RunLimits.start("alice", bucket="direct").check_call()
        assert (stopped.value.exceeded.budget, stopped.value.exceeded.usage) == ("tokens", 1350)


class _CountingLimits:
    """A run's limits that are used up, and count how often they are asked."""

    def __init__(self) -> None:
        self.queries = 0
        self.reached = None

    def check_call(self) -> None:
        self.queries += 1
        self.reached = self.reached or RunLimitReached(MagicMock(message="Usage quota reached."))
        raise self.reached


@pytest.mark.unit
class TestOneMeaningOfFree:
    """What is charged, what counts toward a token quota and what is gated all follow the model's rates."""

    def _catalog(self, tmp_path, monkeypatch, body: str, **values) -> Settings:
        catalog = tmp_path / "priced"
        catalog.mkdir()
        (catalog / "ocr.yaml").write_text(dedent(body))
        for name in Settings.model_fields:
            monkeypatch.delenv(name, raising=False)
        configured = Settings(_env_file=None, MODELS_CONFIG_DIR=str(catalog), OCR_ENGINE="deepseek", **values)
        monkeypatch.setattr("docsgpt.core.settings.settings", configured)
        monkeypatch.setattr(pricing, "settings", configured)
        ModelRegistry.reset()
        return configured

    @pytest.fixture(autouse=True)
    def _reset_registry(self):
        yield
        ModelRegistry.reset()

    def test_a_price_on_the_default_local_id_is_charged_counted_and_gated(self, tmp_path, monkeypatch, usage_db):
        """Priced through the catalog alone (``OCR_MODEL`` unset), a local Ollama is held to all three."""
        self._catalog(tmp_path, monkeypatch, """
            provider: ocr
            models:
              - id: ollama/deepseek-ocr:3b
                input_cost_per_million: 1.0
                output_cost_per_million: 2.0
        """)
        engine = ocr_parser.DeepseekOcrEngine()
        assert engine.registry_model_id == "ollama/deepseek-ocr:3b"

        with patch("requests.post", return_value=_answer(950, 400)) as post:
            with billed_to("alice", kind="knowledge"):
                engine.ocr_image(Image.new("RGB", (8, 8)))
            # Gated: nobody to pay, or a payer out of allowance, sends nothing.
            with billed_to(None, kind="knowledge"), pytest.raises(ocr_parser.OcrRefusedError) as unpaid:
                engine.ocr_image(Image.new("RGB", (8, 8)))
            limits = _CountingLimits()
            with billed_to("alice", kind="knowledge", limits=limits):
                with pytest.raises(ocr_parser.OcrRefusedError) as broke:
                    engine.ocr_image(Image.new("RGB", (8, 8)))
        assert post.call_count == 1
        assert (unpaid.value.reason, broke.value.reason, limits.queries) == ("no_payer", "budget", 1)

        (row,) = _rows(usage_db)
        assert (row["prompt_tokens"], row["generated_tokens"], row["billed_pages"]) == (950, 400, 1)
        assert float(row["cost"]) == pytest.approx((950 * 1.0 + 400 * 2.0) / 1_000_000)

    def test_a_rate_of_zero_on_a_hosted_endpoint_is_free(self, tmp_path, monkeypatch, usage_db):
        """``0`` says the endpoint is free: nothing is charged, no token is counted and nobody is refused."""
        self._catalog(tmp_path, monkeypatch, f"""
            provider: ocr
            models:
              - id: {NOVITA_OCR}
                input_cost_per_million: 0
                output_cost_per_million: 0
        """, OCR_DEEPSEEK_PROVIDER="novita", OCR_DEEPSEEK_API_KEY="key", QUOTA_UNPRICED_RATE_PER_MILLION=[1.0, 2.0])
        engine = ocr_parser.DeepseekOcrEngine()
        assert engine.registry_model_id == NOVITA_OCR

        limits = _CountingLimits()
        with patch("requests.post", return_value=_answer(950, 400)) as post:
            with billed_to("alice", kind="knowledge", limits=limits):
                engine.ocr_image(Image.new("RGB", (8, 8)))
            with billed_to(None, kind="knowledge"):
                engine.ocr_image(Image.new("RGB", (8, 8)))
        assert post.call_count == 2 and limits.queries == 0

        # The run with a payer leaves a row; the one nobody pays for has no one to record it against.
        (row,) = _rows(usage_db)
        assert (row["model_id"], row["billed_pages"], float(row["cost"])) == (NOVITA_OCR, 1, 0.0)
        assert (row["prompt_tokens"], row["generated_tokens"]) == (0, 0)

    @pytest.mark.parametrize("fallback", [None, [0.0, 0.0]])
    def test_a_hosted_endpoint_nobody_priced_is_gated_and_keeps_its_tokens(
        self, tmp_path, monkeypatch, usage_db, fallback,
    ):
        """No rate is not a rate of 0, nor is a fallback rate of 0: cost 0, with its tokens, and held to a payer."""
        self._catalog(
            tmp_path, monkeypatch, """
            provider: ocr
            models:
              - id: deepinfra/some-new-ocr
        """, OCR_DEEPSEEK_PROVIDER="deepinfra", OCR_DEEPSEEK_MODEL="some-new-ocr", OCR_DEEPSEEK_API_KEY="key",
            QUOTA_UNPRICED_RATE_PER_MILLION=fallback,
        )
        engine = ocr_parser.DeepseekOcrEngine()
        with patch("requests.post", return_value=_answer(950, 400)) as post:
            with billed_to("alice", kind="knowledge"):
                engine.ocr_image(Image.new("RGB", (8, 8)))
            with billed_to(None, kind="knowledge"), pytest.raises(ocr_parser.OcrRefusedError):
                engine.ocr_image(Image.new("RGB", (8, 8)))
        assert post.call_count == 1
        (row,) = _rows(usage_db)
        assert (row["prompt_tokens"], row["generated_tokens"], float(row["cost"])) == (950, 400, 0.0)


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

"""OCR models in the model registry: priced like any model, and never offered for chat."""

from __future__ import annotations

import logging
from textwrap import dedent

import pytest

from docsgpt import pricing
from docsgpt.core.model_registry import (
    ModelRegistry,
    check_model_setup,
    diagnose_ocr_setup,
    load_catalog_models,
    load_ocr_models,
    resolve_default_model_id,
)
from docsgpt.core.model_utils import (
    get_all_available_models,
    get_model_capabilities,
    model_is_usable,
    validate_model_id,
)
from docsgpt.core.model_yaml import BUILTIN_MODELS_DIR, ModelYAMLError, load_model_yamls
from docsgpt.core.ocr_models import configured_ocr_model_id, free_ocr_model_id, ocr_is_free
from docsgpt.core.settings import Settings

NOVITA_OCR = "novita/deepseek/deepseek-ocr-2"
DEEPINFRA_OCR = "deepinfra/deepseek-ai/DeepSeek-OCR"
# A model a hosted provider serves that no catalog prices.
UNLISTED_MODEL = "deepseek-ai/DeepSeek-OCR-9"
UNLISTED_OCR = f"deepinfra/{UNLISTED_MODEL}"


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    """Build every ``Settings`` from the test's own values only."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name, raising=False)
    for catalog in load_model_yamls([BUILTIN_MODELS_DIR]):
        if catalog.api_key_env:
            monkeypatch.delenv(catalog.api_key_env, raising=False)
    ModelRegistry.reset()
    yield
    ModelRegistry.reset()


def _settings(monkeypatch, **values: str) -> Settings:
    """Settings as the app would read them from a ``.env`` holding ``values``."""
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return Settings(_env_file=None)


@pytest.fixture
def registry(monkeypatch):
    """Build the process registry from the given ``.env`` values."""

    def build(**values: str) -> ModelRegistry:
        settings = _settings(monkeypatch, **values)
        monkeypatch.setattr("docsgpt.core.settings.settings", settings)
        # ``pricing`` holds its own reference, for the fallback rate.
        monkeypatch.setattr(pricing, "settings", settings)
        ModelRegistry.reset()
        return ModelRegistry()

    return build


def _write(directory, name: str, body: str):
    (directory / name).write_text(dedent(body))
    return directory


# ── The catalog ──────────────────────────────────────────────────────────


@pytest.mark.unit
class TestBuiltInOcrCatalog:
    def test_the_hosted_deepseek_ocr_providers_have_an_entry(self, monkeypatch):
        models = load_ocr_models(_settings(monkeypatch))
        assert {NOVITA_OCR, DEEPINFRA_OCR} <= set(models)
        assert all(model.kind == "ocr" for model in models.values())

    def test_an_entry_names_the_model_its_endpoint_is_sent(self, monkeypatch):
        models = load_ocr_models(_settings(monkeypatch))
        assert models[NOVITA_OCR].upstream_model_id == "deepseek/deepseek-ocr-2"
        assert models[DEEPINFRA_OCR].upstream_model_id == "deepseek-ai/DeepSeek-OCR"

    def test_novita_is_priced_per_token_from_its_published_rate(self, monkeypatch):
        caps = load_ocr_models(_settings(monkeypatch))[NOVITA_OCR].capabilities
        assert (caps.input_cost_per_million, caps.output_cost_per_million) == (0.03, 0.03)
        assert caps.cost_per_page is None

    def test_deepinfra_is_priced_per_token_at_its_reported_rate(self, monkeypatch):
        caps = load_ocr_models(_settings(monkeypatch))[DEEPINFRA_OCR].capabilities
        assert (caps.input_cost_per_million, caps.output_cost_per_million) == (0.03, 0.10)
        assert caps.cost_per_page is None

    def test_no_key_is_needed_for_an_entry_to_register(self, monkeypatch):
        settings = _settings(monkeypatch)
        assert NOVITA_OCR in load_ocr_models(settings)
        # The chat catalog of a deployment without any key is the hosted model alone.
        assert set(load_catalog_models(settings)) == {"docsgpt-local"}


@pytest.mark.unit
class TestOcrYaml:
    def test_a_model_of_an_ocr_catalog_is_an_ocr_model(self, tmp_path, monkeypatch):
        _write(tmp_path, "my-ocr.yaml", """
            provider: ocr
            models:
              - id: mistral-ocr-4-0
                display_name: Mistral OCR
                cost_per_page: 0.004
        """)
        models = load_ocr_models(_settings(monkeypatch, MODELS_CONFIG_DIR=str(tmp_path)))
        entry = models["mistral-ocr-4-0"]
        assert entry.kind == "ocr" and entry.provider.value == "ocr"
        assert entry.capabilities.cost_per_page == 0.004

    def test_kind_ocr_may_be_spelled_out(self, tmp_path, monkeypatch):
        _write(tmp_path, "my-ocr.yaml", """
            provider: ocr
            models:
              - id: page-reader
                kind: ocr
                cost_per_page: 0.001
        """)
        models = load_ocr_models(_settings(monkeypatch, MODELS_CONFIG_DIR=str(tmp_path)))
        assert models["page-reader"].kind == "ocr"

    def test_an_ocr_model_in_a_chat_providers_catalog_stays_out_of_chat(self, tmp_path, monkeypatch):
        _write(tmp_path, "novita-extra.yaml", """
            provider: novita
            models:
              - id: some/chat-model
                display_name: A chat model
              - id: some/ocr-model
                kind: ocr
                input_cost_per_million: 0.5
                output_cost_per_million: 0.5
        """)
        settings = _settings(monkeypatch, MODELS_CONFIG_DIR=str(tmp_path), NOVITA_API_KEY="n-key")
        chat = load_catalog_models(settings)
        assert "some/chat-model" in chat and "some/ocr-model" not in chat
        # ...and registers as an OCR model with or without that provider's key.
        assert "some/ocr-model" in load_ocr_models(settings)
        assert "some/ocr-model" in load_ocr_models(_settings(monkeypatch, NOVITA_API_KEY=""))

    def test_an_operator_file_overrides_a_built_in_rate(self, tmp_path, monkeypatch):
        _write(tmp_path, "ocr-rates.yaml", f"""
            provider: ocr
            models:
              - id: {DEEPINFRA_OCR}
                upstream_model_id: deepseek-ai/DeepSeek-OCR
                input_cost_per_million: 0.05
                output_cost_per_million: 0.2
        """)
        caps = load_ocr_models(_settings(monkeypatch, MODELS_CONFIG_DIR=str(tmp_path)))[DEEPINFRA_OCR].capabilities
        assert (caps.input_cost_per_million, caps.output_cost_per_million) == (0.05, 0.2)

    def test_one_id_cannot_be_both_a_chat_and_an_ocr_model(self, tmp_path):
        _write(tmp_path, "a-chat.yaml", """
            provider: novita
            models:
              - id: shared/id
        """)
        _write(tmp_path, "b-ocr.yaml", """
            provider: ocr
            models:
              - id: shared/id
                cost_per_page: 0.001
        """)
        with pytest.raises(ModelYAMLError, match="shared/id.*both"):
            load_model_yamls([tmp_path])

    def test_redefining_an_id_of_one_kind_is_a_warning_that_names_the_kind(self, tmp_path, caplog):
        for name in ("a.yaml", "b.yaml"):
            _write(tmp_path, name, """
                provider: ocr
                models:
                  - id: page-reader
                    cost_per_page: 0.001
            """)
        with caplog.at_level(logging.WARNING, logger="docsgpt.core.model_yaml"):
            load_model_yamls([tmp_path])
        (warning,) = [r.getMessage() for r in caplog.records if "page-reader" in r.getMessage()]
        assert "OCR model" in warning and "later wins" in warning

    @pytest.mark.parametrize("body, problem", [
        ("provider: ocr\nmodels:\n  - id: x\n    kind: chat\n", "kind"),
        ("provider: ocr\nmodels:\n  - id: x\n    kind: vision\n", "kind"),
        ("provider: ocr\nmodels:\n  - id: x\n    cost_per_page: -1\n", "cost_per_page"),
    ])
    def test_a_bad_entry_stops_the_load(self, tmp_path, body, problem):
        (tmp_path / "bad.yaml").write_text(body)
        with pytest.raises(ModelYAMLError, match=problem):
            load_model_yamls([tmp_path])


# ── Hidden from chat ─────────────────────────────────────────────────────


@pytest.mark.unit
class TestOcrModelsAreNotChatModels:
    def test_no_listing_returns_one(self, registry):
        reg = registry(NOVITA_API_KEY="n-key")
        assert reg.get_ocr_model(NOVITA_OCR) is not None
        chat_ids = {"deepseek/deepseek-v4-pro", "moonshotai/kimi-k2.6", "zai-org/glm-5", "docsgpt-local"}
        assert {m.id for m in reg.get_all_models()} == chat_ids
        assert {m.id for m in reg.get_enabled_models()} == chat_ids
        assert set(reg.models) == chat_ids
        assert all(m.kind == "chat" for m in reg.get_all_models())
        assert set(get_all_available_models()) == chat_ids

    def test_none_resolves_as_a_model_to_chat_with(self, registry):
        reg = registry(NOVITA_API_KEY="n-key")
        for ocr_id in (NOVITA_OCR, DEEPINFRA_OCR):
            assert reg.is_ocr_model(ocr_id)
            assert reg.get_model(ocr_id) is None
            assert not reg.model_exists(ocr_id)
            assert not validate_model_id(ocr_id)
            assert not model_is_usable(ocr_id)
            assert get_model_capabilities(ocr_id) is None
        assert not reg.is_ocr_model("deepseek/deepseek-v4-pro")
        assert not reg.is_ocr_model(None)

    def test_none_is_ever_the_default_model(self, monkeypatch):
        settings = _settings(monkeypatch, LLM_NAME=NOVITA_OCR)
        models = load_catalog_models(settings)
        assert resolve_default_model_id(settings, models) == "docsgpt-local"
        assert resolve_default_model_id(settings, {}) is None

    def test_api_models_lists_none(self, registry):
        from flask import Flask

        from docsgpt.api.user.models.routes import ModelsListResource

        registry(NOVITA_API_KEY="n-key")
        with Flask(__name__).test_request_context("/api/models"):
            body = ModelsListResource().get().get_json()
        ids = {model["id"] for model in body["models"]}
        assert "deepseek/deepseek-v4-pro" in ids
        assert not ids & {NOVITA_OCR, DEEPINFRA_OCR}
        assert body["default_model_id"] not in (NOVITA_OCR, DEEPINFRA_OCR)

    def test_the_admin_and_drafter_pickers_list_none(self, registry):
        from docsgpt.api.admin.defaults import _builtin_models
        from docsgpt.drafter.catalog import Workspace, load_models

        registry(NOVITA_API_KEY="n-key")
        workspace = Workspace()
        load_models("alice", workspace)
        for offered in ({m["id"] for m in _builtin_models()}, {m["id"] for m in workspace.models}):
            assert "deepseek/deepseek-v4-pro" in offered
            assert not offered & {NOVITA_OCR, DEEPINFRA_OCR}

    def test_a_chat_request_naming_one_is_refused(self, registry):
        from docsgpt.llm.llm_creator import LLMCreator, ModelNotAvailableError

        registry(NOVITA_API_KEY="n-key")
        with pytest.raises(ModelNotAvailableError, match="OCR model"):
            LLMCreator.create_llm("novita", "n-key", None, {"sub": "alice"}, model_id=NOVITA_OCR)

    def test_a_request_that_picks_one_is_an_invalid_model(self, registry):
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        registry(NOVITA_API_KEY="n-key")
        processor = StreamProcessor.__new__(StreamProcessor)
        processor.data = {"model_id": NOVITA_OCR}
        processor.initial_user_id = "alice"
        processor.agent_config = {}
        processor._agent_data = None
        with pytest.raises(ValueError, match="Invalid model_id"):
            processor._validate_and_set_model()


# ── Which entry is the live OCR model ────────────────────────────────────


@pytest.mark.unit
class TestConfiguredOcrModel:
    @pytest.mark.parametrize("values, expected", [
        ({"OCR_ENGINE": "deepseek", "OCR_DEEPSEEK_PROVIDER": "novita"}, NOVITA_OCR),
        ({"OCR_ENGINE": "deepseek", "OCR_DEEPSEEK_PROVIDER": "deepinfra"}, DEEPINFRA_OCR),
        ({"OCR_ENGINE": "deepseek"}, "ollama/deepseek-ocr:3b"),
        ({"OCR_ENGINE": "deepseek", "OCR_DEEPSEEK_PROVIDER": "vllm"}, "vllm/deepseek-ai/DeepSeek-OCR"),
        (
            {"OCR_ENGINE": "deepseek", "OCR_DEEPSEEK_PROVIDER": "novita", "OCR_DEEPSEEK_MODEL": "deepseek/next"},
            "novita/deepseek/next",
        ),
        (
            {"OCR_ENGINE": "deepseek", "OCR_DEEPSEEK_PROVIDER": "custom", "OCR_DEEPSEEK_MODEL": "my-ocr",
             "OCR_DEEPSEEK_URL": "https://ocr.example.com/v1/chat/completions"},
            "custom/my-ocr",
        ),
    ])
    def test_unset_it_is_what_the_engine_settings_imply(self, monkeypatch, values, expected):
        assert configured_ocr_model_id(_settings(monkeypatch, **values)) == expected

    @pytest.mark.parametrize("engine", ["tesseract", "auto", "ocrmac", "rapidocr"])
    def test_a_local_engine_has_no_model(self, monkeypatch, engine):
        assert configured_ocr_model_id(_settings(monkeypatch, OCR_ENGINE=engine)) is None

    def test_every_engine_is_known_as_local_or_remote(self):
        """A new engine must be added to one side: an unknown one is never taken for local."""
        from docsgpt.core.ocr_models import LOCAL_OCR_ENGINES
        from docsgpt.parser.file.ocr_parser import VALID_OCR_ENGINES

        assert LOCAL_OCR_ENGINES | {"deepseek"} == set(VALID_OCR_ENGINES)

    def test_ocr_model_names_the_entry_outright(self, monkeypatch):
        settings = _settings(
            monkeypatch, OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="custom", OCR_MODEL="mistral-ocr-4-0",
        )
        assert configured_ocr_model_id(settings) == "mistral-ocr-4-0"

    def test_the_process_settings_are_the_default(self, monkeypatch):
        monkeypatch.setattr(
            "docsgpt.core.settings.settings",
            _settings(monkeypatch, OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="novita"),
        )
        assert configured_ocr_model_id() == NOVITA_OCR


# ── What a request costs ─────────────────────────────────────────────────


@pytest.mark.unit
class TestOcrPricing:
    @pytest.fixture
    def priced(self, tmp_path, registry):
        _write(tmp_path, "ocr.yaml", """
            provider: ocr
            models:
              - id: per-page
                cost_per_page: 0.004
              - id: per-token
                input_cost_per_million: 0.03
                output_cost_per_million: 0.10
              - id: both
                cost_per_page: 0.001
                input_cost_per_million: 1.0
                output_cost_per_million: 2.0
              - id: free
                cost_per_page: 0
              - id: no-price
        """)

        def build(**values: str) -> ModelRegistry:
            return registry(MODELS_CONFIG_DIR=str(tmp_path), **values)

        return build

    def test_per_page(self, priced):
        priced()
        assert pricing.compute_ocr_cost_usd("per-page", pages=30) == pytest.approx(0.12)
        # Tokens an engine reports are not billed again when only pages have a rate.
        assert pricing.compute_ocr_cost_usd("per-page", pages=30, prompt_tokens=10**6) == pytest.approx(0.12)

    def test_per_token(self, priced):
        priced()
        cost = pricing.compute_ocr_cost_usd("per-token", pages=1, prompt_tokens=950, generated_tokens=400)
        assert cost == pytest.approx((950 * 0.03 + 400 * 0.10) / 1_000_000)

    def test_both_rates_add_up(self, priced):
        priced()
        cost = pricing.compute_ocr_cost_usd("both", pages=2, prompt_tokens=1000, generated_tokens=500)
        assert cost == pytest.approx(0.002 + (1000 * 1.0 + 500 * 2.0) / 1_000_000)

    @pytest.mark.parametrize("model", ["no-price", "not-in-the-catalog", None])
    def test_unpriced_is_recorded_at_zero(self, priced, model):
        priced()
        assert pricing.compute_ocr_cost_usd(model, pages=30, prompt_tokens=10**6, generated_tokens=10**6) == 0.0
        assert pricing.resolve_ocr_rates(model) is None
        assert not pricing.is_priced(model)

    def test_a_rate_of_zero_is_a_price(self, priced):
        priced()
        assert pricing.compute_ocr_cost_usd("free", pages=30) == 0.0
        assert pricing.is_priced("free") and pricing.is_priced("per-page") and pricing.is_priced("per-token")

    def test_the_operators_fallback_rate_prices_an_unpriced_models_tokens(self, priced):
        priced(QUOTA_UNPRICED_RATE_PER_MILLION="2,4")
        cost = pricing.compute_ocr_cost_usd("no-price", pages=5, prompt_tokens=1000, generated_tokens=500)
        assert cost == pytest.approx((1000 * 2 + 500 * 4) / 1_000_000)
        assert pricing.compute_ocr_cost_usd("per-page", pages=5, prompt_tokens=1000) == pytest.approx(0.02)

    @pytest.mark.parametrize("provider, model_id", [
        ("ollama", "ollama/deepseek-ocr:3b"), ("vllm", "vllm/deepseek-ai/DeepSeek-OCR"),
    ])
    def test_ocr_on_the_operators_own_hardware_is_free_whatever_the_fallback_rate(
        self, registry, provider, model_id,
    ):
        registry(
            OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER=provider, QUOTA_UNPRICED_RATE_PER_MILLION="1,2",
        )
        assert configured_ocr_model_id() == model_id
        assert pricing.resolve_ocr_rates(model_id) == pricing.OcrRates(per_page=0.0, prompt=0.0, generated=0.0)
        assert pricing.compute_ocr_cost_usd(model_id, pages=5, prompt_tokens=10**6, generated_tokens=10**6) == 0.0
        # Free, which is a price: it is not listed among the unpriced models.
        assert pricing.is_priced(model_id)

    def test_the_fallback_rate_still_prices_a_hosted_or_custom_endpoint_without_one(self, registry):
        registry(
            OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="deepinfra", OCR_DEEPSEEK_MODEL=UNLISTED_MODEL,
            QUOTA_UNPRICED_RATE_PER_MILLION="1,2",
        )
        cost = pricing.compute_ocr_cost_usd(UNLISTED_OCR, pages=5, prompt_tokens=10**6, generated_tokens=10**6)
        assert cost == pytest.approx(3.0)

    def test_deepinfra_costs_its_catalog_rate(self, registry):
        registry(OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="deepinfra")
        cost = pricing.compute_ocr_cost_usd(DEEPINFRA_OCR, pages=5, prompt_tokens=10**6, generated_tokens=10**6)
        assert cost == pytest.approx(0.13)
        assert pricing.is_priced(DEEPINFRA_OCR)

    def test_naming_an_entry_for_own_hardware_prices_it_as_the_entry_says(self, registry, tmp_path):
        _write(tmp_path, "ocr.yaml", """
            provider: ocr
            models:
              - id: our-gpu
                cost_per_page: 0.001
        """)
        registry(
            OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="vllm", OCR_MODEL="our-gpu",
            MODELS_CONFIG_DIR=str(tmp_path), QUOTA_UNPRICED_RATE_PER_MILLION="1,2",
        )
        assert pricing.compute_ocr_cost_usd("our-gpu", pages=10, prompt_tokens=10**6) == pytest.approx(0.01)
        # The derived id is no longer the live model, so it gets no free pass.
        assert pricing.resolve_ocr_rates("vllm/deepseek-ai/DeepSeek-OCR") == pricing.OcrRates(
            prompt=1.0, generated=2.0, from_fallback=True,
        )

    def test_a_chat_model_is_not_priced_as_an_ocr_model(self, priced):
        priced(NOVITA_API_KEY="n-key")
        assert pricing.resolve_ocr_rates("deepseek/deepseek-v4-pro") is None
        assert pricing.compute_ocr_cost_usd("deepseek/deepseek-v4-pro", pages=3, prompt_tokens=10**6) == 0.0
        # ...and an OCR model's rates never price a chat call.
        assert pricing.compute_cost_usd("per-token", 10**6, 10**6) == 0.0

    def test_the_built_in_novita_rate(self, registry):
        registry()
        cost = pricing.compute_ocr_cost_usd(NOVITA_OCR, pages=1, prompt_tokens=950, generated_tokens=400)
        assert cost == pytest.approx(1350 * 0.03 / 1_000_000)


# ── What "free" means ────────────────────────────────────────────────────


@pytest.mark.unit
class TestFreeOcr:
    """One rule, read from the rates: OCR is free when it is a local engine or every rate it has is 0."""

    @pytest.mark.parametrize("engine", ["tesseract", "auto", "ocrmac", "rapidocr"])
    def test_an_engine_inside_the_worker_is_free_and_has_no_model(self, registry, engine):
        registry(OCR_ENGINE=engine, QUOTA_UNPRICED_RATE_PER_MILLION="1,2")
        assert ocr_is_free() is True and free_ocr_model_id() is None

    @pytest.mark.parametrize("provider, model_id", [
        ("ollama", "ollama/deepseek-ocr:3b"), ("vllm", "vllm/deepseek-ai/DeepSeek-OCR"),
    ])
    def test_own_hardware_with_no_price_put_on_it_is_free(self, registry, provider, model_id):
        registry(OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER=provider, QUOTA_UNPRICED_RATE_PER_MILLION="1,2")
        assert ocr_is_free() is True and free_ocr_model_id() == model_id

    def test_a_price_on_the_default_local_id_is_not_free(self, registry, tmp_path):
        """An operator may price their own GPU without ``OCR_MODEL``: by an entry under the id it already has."""
        _write(tmp_path, "ocr.yaml", """
            provider: ocr
            models:
              - id: ollama/deepseek-ocr:3b
                input_cost_per_million: 1.0
                output_cost_per_million: 2.0
        """)
        registry(OCR_ENGINE="deepseek", MODELS_CONFIG_DIR=str(tmp_path))
        assert configured_ocr_model_id() == "ollama/deepseek-ocr:3b"
        assert pricing.resolve_ocr_rates("ollama/deepseek-ocr:3b") == pricing.OcrRates(prompt=1.0, generated=2.0)
        assert ocr_is_free() is False and free_ocr_model_id() is None

    @pytest.mark.parametrize("rates", [
        "cost_per_page: 0",
        "input_cost_per_million: 0\n                output_cost_per_million: 0",
        "cost_per_page: 0\n                input_cost_per_million: 0\n                output_cost_per_million: 0",
    ])
    def test_a_hosted_endpoint_whose_every_rate_is_zero_is_free(self, registry, tmp_path, rates):
        _write(tmp_path, "ocr.yaml", f"""
            provider: ocr
            models:
              - id: {NOVITA_OCR}
                {rates}
        """)
        registry(
            OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="novita", MODELS_CONFIG_DIR=str(tmp_path),
            QUOTA_UNPRICED_RATE_PER_MILLION="1,2",
        )
        assert ocr_is_free() is True and free_ocr_model_id() == NOVITA_OCR

    def test_one_rate_above_zero_is_not_free(self, registry, tmp_path):
        _write(tmp_path, "ocr.yaml", f"""
            provider: ocr
            models:
              - id: {NOVITA_OCR}
                cost_per_page: 0
                input_cost_per_million: 0
                output_cost_per_million: 0.10
        """)
        registry(OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="novita", MODELS_CONFIG_DIR=str(tmp_path))
        assert ocr_is_free() is False and free_ocr_model_id() is None

    @pytest.mark.parametrize("side, tokens, cost", [
        ("input_cost_per_million: 0.5", {"prompt_tokens": 10**6, "generated_tokens": 10**6}, 0.5),
        ("output_cost_per_million: 2", {"prompt_tokens": 10**6, "generated_tokens": 10**6}, 2.0),
    ])
    def test_one_token_rate_declared_alone_is_charged_and_is_not_free(self, registry, tmp_path, side, tokens, cost):
        """A rate above 0 makes the model billable, whatever else its entry leaves out or sets to 0."""
        _write(tmp_path, "ocr.yaml", f"""
            provider: ocr
            models:
              - id: {NOVITA_OCR}
                cost_per_page: 0
                {side}
              - id: one-sided
                {side}
        """)
        registry(
            OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="novita", MODELS_CONFIG_DIR=str(tmp_path),
            QUOTA_UNPRICED_RATE_PER_MILLION="7,7",
        )
        assert ocr_is_free() is False and free_ocr_model_id() is None
        assert pricing.compute_ocr_cost_usd(NOVITA_OCR, pages=3, **tokens) == pytest.approx(cost)
        # Without a page rate too: the rate it has is its price, not the fallback for unpriced models.
        rates = pricing.resolve_ocr_rates("one-sided")
        assert rates.from_fallback is False and rates.per_page is None
        assert pricing.compute_ocr_cost_usd("one-sided", pages=3, **tokens) == pytest.approx(cost)

    def test_the_built_in_hosted_entries_are_not_free(self, registry):
        registry(OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="novita")
        assert ocr_is_free() is False and free_ocr_model_id() is None

    @pytest.mark.parametrize("fallback", [{}, {"QUOTA_UNPRICED_RATE_PER_MILLION": "1,2"}])
    def test_a_hosted_endpoint_nobody_priced_is_not_free(self, registry, fallback):
        """Recorded at cost 0 for want of a rate, which is not a rate of 0: it may well bill."""
        registry(
            OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="deepinfra", OCR_DEEPSEEK_MODEL=UNLISTED_MODEL, **fallback,
        )
        assert ocr_is_free() is False and free_ocr_model_id() is None

    def test_a_fallback_rate_of_zero_makes_nothing_free(self, registry):
        """The fallback prices models nobody priced; set to 0 it still is no entry saying the endpoint is free."""
        registry(
            OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="deepinfra", OCR_DEEPSEEK_MODEL=UNLISTED_MODEL,
            QUOTA_UNPRICED_RATE_PER_MILLION="0,0",
        )
        rates = pricing.resolve_ocr_rates(UNLISTED_OCR)
        assert (rates.prompt, rates.generated, rates.from_fallback) == (0.0, 0.0, True)
        assert rates.free is False
        assert pricing.compute_ocr_cost_usd(UNLISTED_OCR, pages=3, prompt_tokens=10**6) == 0.0
        assert ocr_is_free() is False and free_ocr_model_id() is None

    def test_own_hardware_named_with_ocr_model_is_as_free_as_its_entry_says(self, registry, tmp_path):
        _write(tmp_path, "ocr.yaml", """
            provider: ocr
            models:
              - id: our-gpu
                cost_per_page: 0.001
              - id: our-free-gpu
                cost_per_page: 0
        """)
        registry(OCR_ENGINE="deepseek", OCR_MODEL="our-gpu", MODELS_CONFIG_DIR=str(tmp_path))
        assert ocr_is_free() is False
        registry(OCR_ENGINE="deepseek", OCR_MODEL="our-free-gpu", MODELS_CONFIG_DIR=str(tmp_path))
        assert ocr_is_free() is True and free_ocr_model_id() == "our-free-gpu"
        # An id no catalog holds has no rate at all: the operator named it, so it is not waved through.
        registry(OCR_ENGINE="deepseek", OCR_MODEL="not-in-the-catalog", MODELS_CONFIG_DIR=str(tmp_path))
        assert ocr_is_free() is False and free_ocr_model_id() is None

    def test_an_engine_this_build_does_not_know_is_not_free(self, registry):
        from types import SimpleNamespace

        registry()
        fork = SimpleNamespace(OCR_ENGINE="mistral", OCR_MODEL=None)
        assert ocr_is_free(fork) is False and free_ocr_model_id(fork) is None


# ── The boot warning ─────────────────────────────────────────────────────


def _problems(monkeypatch, **values: str):
    settings = _settings(monkeypatch, **values)
    return diagnose_ocr_setup(settings, load_ocr_models(settings))


@pytest.mark.unit
class TestUnpricedOcrWarning:
    def test_a_hosted_provider_without_a_rate_is_reported(self, monkeypatch, tmp_path):
        _write(tmp_path, "ocr.yaml", f"""
            provider: ocr
            models:
              - id: {UNLISTED_OCR}
                upstream_model_id: {UNLISTED_MODEL}
        """)
        (problem,) = _problems(
            monkeypatch, OCR_ENABLED="true", OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="deepinfra",
            OCR_DEEPSEEK_MODEL=UNLISTED_MODEL, MODELS_CONFIG_DIR=str(tmp_path),
        )
        assert problem.level == logging.WARNING
        assert UNLISTED_OCR in problem.message and "has no rate" in problem.message
        assert "cost 0" in problem.message

    @pytest.mark.parametrize("provider", ["novita", "deepinfra"])
    def test_a_priced_provider_is_not(self, monkeypatch, provider):
        assert _problems(
            monkeypatch, OCR_ENABLED="true", OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER=provider,
        ) == []

    def test_a_model_the_catalog_does_not_know_is_reported(self, monkeypatch):
        (problem,) = _problems(
            monkeypatch, OCR_ENABLED="true", OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="novita",
            OCR_DEEPSEEK_MODEL="deepseek/deepseek-ocr-9",
        )
        assert "novita/deepseek/deepseek-ocr-9" in problem.message

    @pytest.mark.parametrize("provider", ["ollama", "vllm"])
    def test_a_local_server_costs_nothing_and_is_not_reported(self, monkeypatch, provider):
        assert _problems(
            monkeypatch, OCR_ENABLED="true", OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER=provider,
        ) == []

    def test_an_entry_without_a_rate_for_own_hardware_is_not_reported(self, monkeypatch, tmp_path):
        """Nobody priced it, so pricing takes it as free: a warning that it "has no rate" would be false."""
        _write(tmp_path, "ocr.yaml", """
            provider: ocr
            models:
              - id: ollama/deepseek-ocr:3b
                display_name: Our Ollama
        """)
        values = {"OCR_ENABLED": "true", "OCR_ENGINE": "deepseek", "MODELS_CONFIG_DIR": str(tmp_path)}
        assert _problems(monkeypatch, **values) == []
        # Named with OCR_MODEL, the same entry is one the operator means to price: it is reported.
        (problem,) = _problems(monkeypatch, OCR_MODEL="ollama/deepseek-ocr:3b", **values)
        assert "has no rate" in problem.message

    def test_an_entry_with_one_token_rate_is_priced_and_not_reported(self, monkeypatch, tmp_path):
        _write(tmp_path, "ocr.yaml", f"""
            provider: ocr
            models:
              - id: {UNLISTED_OCR}
                output_cost_per_million: 0.10
        """)
        assert _problems(
            monkeypatch, OCR_ENABLED="true", OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="deepinfra",
            OCR_DEEPSEEK_MODEL=UNLISTED_MODEL, MODELS_CONFIG_DIR=str(tmp_path),
        ) == []

    @pytest.mark.parametrize("values, missing", [
        ({"OCR_DEEPSEEK_PROVIDER": "deepinfra", "OCR_DEEPSEEK_MODEL": UNLISTED_MODEL}, "is not in the model catalogs"),
        ({"OCR_MODEL": "not-in-the-catalog"}, "is not an OCR model"),
    ])
    def test_the_warning_says_what_a_fallback_rate_records(self, monkeypatch, values, missing):
        """With ``QUOTA_UNPRICED_RATE_PER_MILLION`` set an unpriced model is charged at it, not recorded at 0."""
        common = {"OCR_ENABLED": "true", "OCR_ENGINE": "deepseek", **values}
        (unpriced,) = _problems(monkeypatch, **common)
        assert missing in unpriced.message and "recorded at cost 0" in unpriced.message
        (fallback,) = _problems(monkeypatch, QUOTA_UNPRICED_RATE_PER_MILLION="1,2", **common)
        assert missing in fallback.message and "recorded at cost 0" not in fallback.message
        assert "QUOTA_UNPRICED_RATE_PER_MILLION" in fallback.message

    def test_a_custom_endpoint_is_reported_until_it_has_a_rate(self, monkeypatch, tmp_path):
        values = {
            "OCR_ATTACHMENTS_ENABLED": "true", "OCR_ENGINE": "deepseek", "OCR_DEEPSEEK_PROVIDER": "custom",
            "OCR_DEEPSEEK_MODEL": "my-ocr", "OCR_DEEPSEEK_URL": "https://ocr.example.com/v1/chat/completions",
        }
        (problem,) = _problems(monkeypatch, **values)
        assert "custom/my-ocr" in problem.message
        _write(tmp_path, "ocr.yaml", """
            provider: ocr
            models:
              - id: custom/my-ocr
                cost_per_page: 0
        """)
        assert _problems(monkeypatch, MODELS_CONFIG_DIR=str(tmp_path), **values) == []

    @pytest.mark.parametrize("engine", ["tesseract", "auto", "ocrmac", "rapidocr"])
    def test_a_local_engine_is_not_reported(self, monkeypatch, engine):
        assert _problems(monkeypatch, OCR_ENABLED="true", OCR_ENGINE=engine) == []

    def test_an_engine_this_build_does_not_know_must_name_its_model(self, monkeypatch):
        """A fork's remote engine is not taken for a local one: unset, its OCR would be free in silence."""
        from types import SimpleNamespace

        from docsgpt.core.ocr_models import ocr_runs_on_own_hardware

        settings = _settings(monkeypatch, OCR_ENABLED="true")
        fork = SimpleNamespace(
            OCR_ENABLED=True, OCR_ATTACHMENTS_ENABLED=False, OCR_ENGINE="mistral", OCR_MODEL=None,
        )
        assert not ocr_runs_on_own_hardware(fork)
        assert configured_ocr_model_id(fork) is None
        (problem,) = diagnose_ocr_setup(fork, load_ocr_models(settings))
        assert problem.level == logging.WARNING
        assert "OCR_ENGINE=mistral" in problem.message and "OCR_MODEL" in problem.message
        fork.OCR_MODEL = NOVITA_OCR
        assert diagnose_ocr_setup(fork, load_ocr_models(settings)) == []

    def test_nothing_is_reported_while_ocr_is_off(self, monkeypatch):
        assert _problems(
            monkeypatch, OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="deepinfra", OCR_DEEPSEEK_MODEL=UNLISTED_MODEL,
        ) == []

    def test_ocr_model_naming_no_ocr_entry_is_reported(self, monkeypatch):
        (problem,) = _problems(
            monkeypatch, OCR_ENABLED="true", OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="novita",
            OCR_MODEL="deepseek/deepseek-v4-pro",
        )
        assert "OCR_MODEL=deepseek/deepseek-v4-pro" in problem.message

    def test_the_startup_check_logs_it_once(self, monkeypatch, caplog):
        settings = _settings(
            monkeypatch, OCR_ENABLED="true", OCR_ENGINE="deepseek", OCR_DEEPSEEK_PROVIDER="deepinfra",
            OCR_DEEPSEEK_MODEL=UNLISTED_MODEL,
        )
        with caplog.at_level(logging.WARNING, logger="docsgpt.core.model_registry"):
            problems = check_model_setup(settings)
        unpriced = [record for record in caplog.records if UNLISTED_OCR in record.getMessage()]
        assert len(unpriced) == 1 and unpriced[0].levelno == logging.WARNING
        assert any(UNLISTED_OCR in problem.message for problem in problems)

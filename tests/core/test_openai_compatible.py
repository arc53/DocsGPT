"""Tests for the openai_compatible provider.

Covers YAML loading from a temp directory, multiple coexisting catalogs
(Mistral + Together), env-var-based credential resolution, the legacy
OPENAI_BASE_URL + LLM_NAME fallback, and end-to-end model dispatch
through LLMCreator.
"""

from __future__ import annotations

from pathlib import Path
from textwrap import dedent
from unittest.mock import MagicMock, patch

import pytest

from docsgpt.core.model_registry import ModelRegistry
from docsgpt.core.model_settings import ModelProvider
from docsgpt.core.model_yaml import BUILTIN_MODELS_DIR, load_model_yamls


def _make_settings(**overrides):
    s = MagicMock()
    s.OPENAI_BASE_URL = None
    s.OPENAI_API_KEY = None
    s.OPENAI_API_BASE = None
    s.ANTHROPIC_API_KEY = None
    s.GOOGLE_API_KEY = None
    s.GROQ_API_KEY = None
    s.OPEN_ROUTER_API_KEY = None
    s.NOVITA_API_KEY = None
    s.LLM_PROVIDER = ""
    s.LLM_NAME = None
    s.API_KEY = None
    s.MODELS_CONFIG_DIR = None
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


def _write_mistral_yaml(directory: Path) -> Path:
    path = directory / "mistral.yaml"
    path.write_text(dedent("""
        provider: openai_compatible
        display_provider: mistral
        api_key_env: MISTRAL_API_KEY
        base_url: https://api.mistral.ai/v1
        defaults:
          supports_tools: true
          context_window: 128000
        models:
          - id: mistral-large-latest
            display_name: Mistral Large
          - id: mistral-small-latest
            display_name: Mistral Small
    """))
    return path


def _write_keyless_yaml(directory: Path) -> Path:
    """A local server (Ollama) that takes no key, so the YAML names none."""
    path = directory / "ollama.yaml"
    path.write_text(dedent("""
        provider: openai_compatible
        display_provider: ollama
        base_url: http://localhost:11434/v1
        models:
          - id: llama3.2
            display_name: Llama 3.2
    """))
    return path


def _write_together_yaml(directory: Path) -> Path:
    path = directory / "together.yaml"
    path.write_text(dedent("""
        provider: openai_compatible
        display_provider: together
        api_key_env: TOGETHER_API_KEY
        base_url: https://api.together.xyz/v1
        defaults:
          supports_tools: true
        models:
          - id: meta-llama/Llama-3.3-70B-Instruct-Turbo
            display_name: Llama 3.3 70B (Together)
    """))
    return path


@pytest.fixture(autouse=True)
def _reset_registry(monkeypatch):
    # Builtin openai_compatible catalogs (e.g. deepseek.yaml) activate when
    # their api_key_env is present in os.environ, which the openai_compatible
    # provider reads directly, independent of the patched settings. Clear it
    # so a key leaked by another test (or present in the dev .env) doesn't add
    # extra models to the exact-match assertions below. Mirrors the delenv
    # guard in test_model_registry_yaml.py.
    for catalog in load_model_yamls([BUILTIN_MODELS_DIR]):
        if catalog.api_key_env:
            monkeypatch.delenv(catalog.api_key_env, raising=False)
    ModelRegistry.reset()
    yield
    ModelRegistry.reset()


# ── YAML-driven catalogs ─────────────────────────────────────────────────


@pytest.mark.unit
class TestYAMLCompatibleProvider:
    def test_mistral_yaml_loads_with_env_key(
        self, tmp_path, monkeypatch
    ):
        _write_mistral_yaml(tmp_path)
        monkeypatch.setenv("MISTRAL_API_KEY", "sk-mistral-test")

        s = _make_settings(MODELS_CONFIG_DIR=str(tmp_path))
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()

        m = reg.get_model("mistral-large-latest")
        assert m is not None
        assert m.provider == ModelProvider.OPENAI_COMPATIBLE
        assert m.display_provider == "mistral"
        assert m.base_url == "https://api.mistral.ai/v1"
        assert m.api_key == "sk-mistral-test"
        assert m.capabilities.supports_tools is True
        assert m.capabilities.context_window == 128000

    def test_yaml_skipped_when_env_var_missing(
        self, tmp_path, monkeypatch
    ):
        _write_mistral_yaml(tmp_path)
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

        s = _make_settings(MODELS_CONFIG_DIR=str(tmp_path))
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()

        # Catalog skipped when no key — no Mistral models in the registry
        assert reg.get_model("mistral-large-latest") is None

    def test_two_compatible_catalogs_coexist_with_separate_keys(
        self, tmp_path, monkeypatch
    ):
        _write_mistral_yaml(tmp_path)
        _write_together_yaml(tmp_path)
        monkeypatch.setenv("MISTRAL_API_KEY", "sk-mistral")
        monkeypatch.setenv("TOGETHER_API_KEY", "sk-together")

        s = _make_settings(MODELS_CONFIG_DIR=str(tmp_path))
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()

        mistral = reg.get_model("mistral-large-latest")
        together = reg.get_model("meta-llama/Llama-3.3-70B-Instruct-Turbo")

        assert mistral.api_key == "sk-mistral"
        assert mistral.base_url == "https://api.mistral.ai/v1"
        assert mistral.display_provider == "mistral"

        assert together.api_key == "sk-together"
        assert together.base_url == "https://api.together.xyz/v1"
        assert together.display_provider == "together"

    def test_one_catalog_enabled_other_skipped(
        self, tmp_path, monkeypatch
    ):
        _write_mistral_yaml(tmp_path)
        _write_together_yaml(tmp_path)
        monkeypatch.setenv("MISTRAL_API_KEY", "sk-mistral")
        monkeypatch.delenv("TOGETHER_API_KEY", raising=False)

        s = _make_settings(MODELS_CONFIG_DIR=str(tmp_path))
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()

        assert reg.get_model("mistral-large-latest") is not None
        assert reg.get_model("meta-llama/Llama-3.3-70B-Instruct-Turbo") is None

    def test_missing_base_url_is_ignored_without_blocking_other_providers(self, tmp_path, monkeypatch, caplog):
        bad = tmp_path / "broken.yaml"
        bad.write_text(dedent("""
            provider: openai_compatible
            api_key_env: SOME_KEY
            models:
              - id: x
                display_name: X
        """))
        monkeypatch.setenv("SOME_KEY", "k")

        s = _make_settings(MODELS_CONFIG_DIR=str(tmp_path), LLM_PROVIDER="openai_compatible", ANTHROPIC_API_KEY="k")
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        assert "base_url" in caplog.text
        assert "x" not in reg.models and "claude-opus-4-7" in reg.models
        assert reg.default_model_id is None

    def test_blank_base_url_is_not_registered(self, tmp_path):
        # A blank endpoint would otherwise send the model to the SDK's default endpoint.
        (tmp_path / "blank.yaml").write_text(dedent("""
            provider: openai_compatible
            base_url: "   "
            models:
              - id: x
                display_name: X
        """))

        s = _make_settings(MODELS_CONFIG_DIR=str(tmp_path))
        with patch("docsgpt.core.settings.settings", s):
            assert "x" not in ModelRegistry().models

    def test_blank_model_base_url_keeps_the_catalog_endpoint(self, tmp_path):
        (tmp_path / "ollama.yaml").write_text(dedent("""
            provider: openai_compatible
            base_url: http://localhost:11434/v1
            models:
              - id: llama3.2
                display_name: Llama 3.2
                base_url: "  "
              - id: qwen3
                display_name: Qwen 3
                base_url: http://gpu-box:8000/v1
        """))

        s = _make_settings(MODELS_CONFIG_DIR=str(tmp_path))
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()

        assert reg.get_model("llama3.2").base_url == "http://localhost:11434/v1"
        assert reg.get_model("qwen3").base_url == "http://gpu-box:8000/v1"

    def test_omitted_api_key_env_means_keyless(self, tmp_path):
        # Was test_missing_api_key_env_raises: omitting api_key_env used to
        # fail boot; now it describes a server that takes no key.
        _write_keyless_yaml(tmp_path)

        s = _make_settings(MODELS_CONFIG_DIR=str(tmp_path))
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()

        model = reg.get_model("llama3.2")
        assert model is not None
        assert model.api_key is None
        assert model.base_url == "http://localhost:11434/v1"

    def test_to_dict_uses_display_provider(
        self, tmp_path, monkeypatch
    ):
        _write_mistral_yaml(tmp_path)
        monkeypatch.setenv("MISTRAL_API_KEY", "sk")

        s = _make_settings(MODELS_CONFIG_DIR=str(tmp_path))
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()

        d = reg.get_model("mistral-large-latest").to_dict()
        # /api/models response shows "mistral", not "openai_compatible"
        assert d["provider"] == "mistral"
        # api_key never leaks into the wire format
        assert "api_key" not in d
        for v in d.values():
            assert v != "sk"

    def test_materialization_preserves_upstream_model_id(
        self, tmp_path, monkeypatch
    ):
        path = _write_mistral_yaml(tmp_path)
        path.write_text(
            dedent("""
                provider: openai_compatible
                display_provider: mistral
                api_key_env: MISTRAL_API_KEY
                base_url: https://api.mistral.ai/v1
                models:
                  - id: mistral-large-high
                    upstream_model_id: mistral-large-latest
                    display_name: Mistral Large (High)
            """)
        )
        monkeypatch.setenv("MISTRAL_API_KEY", "sk")

        s = _make_settings(MODELS_CONFIG_DIR=str(tmp_path))
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()

        assert (
            reg.get_model("mistral-large-high").upstream_model_id
            == "mistral-large-latest"
        )


# ── Legacy OPENAI_BASE_URL fallback ──────────────────────────────────────


@pytest.mark.unit
class TestLegacyOpenAIBaseURLPath:
    def test_legacy_models_now_provided_by_openai_compatible(self):
        s = _make_settings(
            OPENAI_BASE_URL="http://localhost:11434/v1",
            OPENAI_API_KEY="sk-local",
            LLM_PROVIDER="openai",
            LLM_NAME="llama3,gemma",
        )
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()

        ids = {m.id for m in reg.get_all_models()}
        assert ids == {"llama3", "gemma"}

        llama = reg.get_model("llama3")
        assert llama.base_url == "http://localhost:11434/v1"
        assert llama.api_key == "sk-local"
        assert llama.provider == ModelProvider.OPENAI_COMPATIBLE
        # Display provider preserves the historical "openai" label
        assert llama.display_provider == "openai"
        assert llama.to_dict()["provider"] == "openai"

    def test_legacy_uses_api_key_fallback_when_openai_api_key_missing(self):
        s = _make_settings(
            OPENAI_BASE_URL="http://localhost:11434/v1",
            OPENAI_API_KEY=None,
            API_KEY="sk-generic",
            LLM_PROVIDER="openai",
            LLM_NAME="llama3",
        )
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        assert reg.get_model("llama3").api_key == "sk-generic"


# ── Dispatch through LLMCreator ──────────────────────────────────────────


@pytest.mark.unit
class TestLLMCreatorDispatch:
    def test_llmcreator_uses_per_model_api_key_and_base_url(
        self, tmp_path, monkeypatch
    ):
        """End-to-end: when an openai_compatible model is dispatched, the
        per-model api_key + base_url from the registry must override
        whatever the caller passed."""
        _write_mistral_yaml(tmp_path)
        monkeypatch.setenv("MISTRAL_API_KEY", "sk-mistral-real")

        s = _make_settings(MODELS_CONFIG_DIR=str(tmp_path))

        captured = {}

        class _FakeLLM:
            def __init__(
                self, api_key, user_api_key, *args, **kwargs
            ):
                captured["api_key"] = api_key
                captured["base_url"] = kwargs.get("base_url")
                captured["model_id"] = kwargs.get("model_id")

        with patch("docsgpt.core.settings.settings", s):
            ModelRegistry.reset()
            ModelRegistry()  # warm up the registry under patched settings

            # Now patch the OpenAI plugin's class so we can capture the
            # constructor args without spinning up the real OpenAILLM.
            from docsgpt.llm.providers import PROVIDERS_BY_NAME

            with patch.object(
                PROVIDERS_BY_NAME["openai_compatible"],
                "llm_class",
                _FakeLLM,
            ):
                from docsgpt.llm.llm_creator import LLMCreator

                LLMCreator.create_llm(
                    type="openai_compatible",
                    api_key="caller-passed-WRONG-key",
                    user_api_key=None,
                    decoded_token={"sub": "u"},
                    model_id="mistral-large-latest",
                )

        assert captured["api_key"] == "sk-mistral-real"
        assert captured["base_url"] == "https://api.mistral.ai/v1"
        assert captured["model_id"] == "mistral-large-latest"

    def test_keyless_catalog_model_is_sent_no_key(self, tmp_path, monkeypatch):
        """A model from a YAML without ``api_key_env`` reaches its server
        with no key: neither the caller's nor the instance's OpenAI key."""
        _write_keyless_yaml(tmp_path)
        s = _make_settings(MODELS_CONFIG_DIR=str(tmp_path), OPENAI_API_KEY="sk-instance-openai")
        monkeypatch.setattr("docsgpt.llm.openai.settings", s, raising=False)
        monkeypatch.setattr("docsgpt.llm.openai.OpenAI", MagicMock())
        monkeypatch.setattr("docsgpt.llm.openai.StorageCreator.get_storage", MagicMock())

        with patch("docsgpt.core.settings.settings", s):
            ModelRegistry.reset()
            ModelRegistry()
            from docsgpt.llm.llm_creator import LLMCreator

            llm = LLMCreator.create_llm(
                type="openai_compatible",
                api_key="caller-passed-WRONG-key",
                user_api_key=None,
                decoded_token={"sub": "u"},
                model_id="llama3.2",
            )

        from docsgpt.llm.openai import NO_API_KEY

        assert llm.api_key == NO_API_KEY
        assert llm._effective_base_url == "http://localhost:11434/v1"

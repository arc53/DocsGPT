"""Tests for the operator MODELS_CONFIG_DIR.

Covers the operator-supplied directory of model YAMLs that's loaded
after the built-in catalog. Operators use this to add new
``openai_compatible`` providers, extend an existing provider's catalog
with extra models, or override a built-in model's capabilities — all
without forking the repo.
"""

from __future__ import annotations

import logging
from pathlib import Path
from textwrap import dedent
from unittest.mock import MagicMock, Mock, patch

import pytest

from docsgpt.core.model_registry import ModelRegistry
from docsgpt.llm.llm_creator import LLMCreator, ModelNotAvailableError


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
    s.LLM_PROVIDER = "docsgpt"
    s.LLM_NAME = None
    s.API_KEY = None
    s.MODELS_CONFIG_DIR = None
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


@pytest.fixture(autouse=True)
def _reset_registry():
    ModelRegistry.reset()
    yield
    ModelRegistry.reset()


# ── New provider via openai_compatible ───────────────────────────────────


@pytest.mark.unit
class TestOperatorAddsNewProvider:
    def test_drop_in_yaml_appears_in_registry(
        self, tmp_path, monkeypatch
    ):
        (tmp_path / "fireworks.yaml").write_text(dedent("""
            provider: openai_compatible
            display_provider: fireworks
            api_key_env: FIREWORKS_API_KEY
            base_url: https://api.fireworks.ai/inference/v1
            defaults:
              supports_tools: true
            models:
              - id: accounts/fireworks/models/llama-v3p3-70b-instruct
                display_name: Llama 3.3 70B (Fireworks)
        """))
        monkeypatch.setenv("FIREWORKS_API_KEY", "fw-key")

        s = _make_settings(MODELS_CONFIG_DIR=str(tmp_path))
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()

        m = reg.get_model("accounts/fireworks/models/llama-v3p3-70b-instruct")
        assert m is not None
        assert m.api_key == "fw-key"
        assert m.base_url == "https://api.fireworks.ai/inference/v1"
        assert m.display_provider == "fireworks"


# ── Extending an existing provider's catalog ─────────────────────────────


@pytest.mark.unit
class TestOperatorExtendsExistingProvider:
    def test_operator_adds_anthropic_model_to_builtin_catalog(
        self, tmp_path
    ):
        (tmp_path / "anthropic-extra.yaml").write_text(dedent("""
            provider: anthropic
            defaults:
              supports_tools: true
              context_window: 200000
            models:
              - id: claude-haiku-5-0-future
                display_name: Claude Haiku 5.0
        """))

        s = _make_settings(
            ANTHROPIC_API_KEY="sk-ant",
            MODELS_CONFIG_DIR=str(tmp_path),
        )
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()

        # Built-in models still present
        assert reg.get_model("claude-sonnet-4-6") is not None
        assert reg.get_model("claude-opus-4-7") is not None
        # Operator-added model also present
        added = reg.get_model("claude-haiku-5-0-future")
        assert added is not None
        assert added.display_name == "Claude Haiku 5.0"


# ── Overriding a built-in model's capabilities ───────────────────────────


@pytest.mark.unit
class TestOperatorOverridesBuiltinCapabilities:
    def test_operator_yaml_overrides_builtin_context_window(
        self, tmp_path, caplog
    ):
        # Override anthropic claude-haiku-4-5 to claim a 1M context window
        (tmp_path / "anthropic-override.yaml").write_text(dedent("""
            provider: anthropic
            defaults:
              supports_tools: true
              attachments: [image]
              context_window: 1000000
            models:
              - id: claude-haiku-4-5
                display_name: Claude Haiku 4.5 (extended)
                description: Operator-overridden capabilities
        """))

        s = _make_settings(
            ANTHROPIC_API_KEY="sk-ant",
            MODELS_CONFIG_DIR=str(tmp_path),
        )
        with caplog.at_level(logging.WARNING):
            with patch("docsgpt.core.settings.settings", s):
                reg = ModelRegistry()

        m = reg.get_model("claude-haiku-4-5")
        assert m.display_name == "Claude Haiku 4.5 (extended)"
        assert m.description == "Operator-overridden capabilities"
        assert m.capabilities.context_window == 1_000_000

        # And the override warning fires so the operator can audit it
        assert any(
            "claude-haiku-4-5" in rec.message and "redefined" in rec.message
            for rec in caplog.records
        )


@pytest.mark.unit
class TestCatalogPrecedence:
    """Resolve an id in file order before deciding whether its provider can serve it."""

    def test_operator_proxy_replaces_an_enabled_provider(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stored Anthropic selection follows the replacement's key, endpoint and upstream id."""
        model_id = "claude-sonnet-4-6"
        (tmp_path / "proxy.yaml").write_text(dedent(f"""
            provider: openai_compatible
            base_url: https://proxy.example/v1
            api_key_env: PROXY_KEY
            models:
              - id: {model_id}
                upstream_model_id: proxy-sonnet
                context_window: 12345
        """))
        monkeypatch.setenv("PROXY_KEY", "proxy-key")
        settings = _make_settings(
            MODELS_CONFIG_DIR=str(tmp_path), LLM_PROVIDER="anthropic", LLM_NAME=model_id, ANTHROPIC_API_KEY="old"
        )
        monkeypatch.setattr("docsgpt.core.settings.settings", settings)
        anthropic, proxy = Mock(), Mock()
        monkeypatch.setattr("docsgpt.llm.anthropic.Anthropic", anthropic)
        monkeypatch.setattr("docsgpt.llm.openai.OpenAI", proxy)
        assert ModelRegistry().default_model_id == model_id
        llm = LLMCreator.create_llm("anthropic", "old", None, None, model_id=model_id)
        anthropic.assert_not_called()
        proxy.assert_called_once_with(api_key="proxy-key", base_url="https://proxy.example/v1")
        assert llm.model_id == "proxy-sonnet"
        assert llm.capabilities.context_window == 12345

    @pytest.mark.parametrize(
        "replacement",
        [
            "provider: openai_compatible\nbase_url: https://proxy.example/v1\napi_key_env: MISSING_PROXY_KEY",
            "provider: openai_compatible\nbase_url: https://",
            "provider: openai_compatible\nbase_url: https://oai.arc53.com/v1",
            "provider: anthropic",
        ],
        ids=["missing-key", "invalid-endpoint", "hosted-without-opt-in", "inactive-provider"],
    )
    def test_unavailable_replacement_masks_an_enabled_catalog(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: str
    ) -> None:
        """Neither defaults nor saved ids can resurrect a superseded DeepSeek endpoint."""
        model_id = "deepseek-v4-flash"
        (tmp_path / "override.yaml").write_text(f"{replacement}\nmodels:\n  - id: {model_id}\n")
        monkeypatch.setenv("DEEPSEEK_API_KEY", "old")
        monkeypatch.delenv("MISSING_PROXY_KEY", raising=False)
        settings = _make_settings(
            MODELS_CONFIG_DIR=str(tmp_path), LLM_PROVIDER="openai_compatible", LLM_NAME=model_id
        )
        monkeypatch.setattr("docsgpt.core.settings.settings", settings)
        client = Mock()
        monkeypatch.setattr("docsgpt.llm.openai.OpenAI", client)
        registry = ModelRegistry()
        assert registry.default_model_id is None
        assert model_id not in registry.models
        assert "deepseek-v4-pro" in registry.models
        with pytest.raises(ModelNotAvailableError):
            LLMCreator.create_llm("openai_compatible", "old", None, None, model_id=model_id)
        client.assert_not_called()

    def test_overriding_the_first_model_keeps_its_default_position(self, tmp_path: Path) -> None:
        """Changing a model's capabilities should leave the provider's default in place."""
        (tmp_path / "override.yaml").write_text(
            "provider: anthropic\nmodels:\n  - id: claude-opus-4-7\n    context_window: 9000\n"
        )
        settings = _make_settings(MODELS_CONFIG_DIR=str(tmp_path), LLM_PROVIDER="anthropic", API_KEY="ak")
        with patch("docsgpt.core.settings.settings", settings):
            registry = ModelRegistry()
        assert registry.default_model_id == "claude-opus-4-7"
        assert registry.get_model(registry.default_model_id).capabilities.context_window == 9000

    def test_local_names_replace_builtins_but_cannot_revive_disabled_operator_models(self, tmp_path: Path) -> None:
        """A local name must stay on its server even when another plugin supplies the same id."""
        (tmp_path / "disabled.yaml").write_text(
            "provider: openai_compatible\nbase_url: https://proxy.example/v1\n"
            "models:\n  - id: disabled\n    enabled: false\n"
        )
        settings = _make_settings(
            MODELS_CONFIG_DIR=str(tmp_path), LLM_PROVIDER="openai", ANTHROPIC_API_KEY="old",
            OPENAI_BASE_URL="http://localhost:11434/v1", LLM_NAME="disabled,claude-sonnet-4-6,gpt-5.5",
        )
        with patch("docsgpt.core.settings.settings", settings):
            registry = ModelRegistry()
        assert registry.default_model_id == "claude-sonnet-4-6"
        assert registry.get_model("claude-sonnet-4-6").base_url == settings.OPENAI_BASE_URL
        assert registry.get_model("gpt-5.5").base_url == settings.OPENAI_BASE_URL
        assert "disabled" not in {m.id for m in registry.get_enabled_models()}

    @pytest.mark.parametrize("endpoint", ["https://", "https://oai.arc53.com/v1"])
    def test_a_blocked_local_name_does_not_reappear_at_another_provider(self, endpoint: str) -> None:
        """An invalid or hidden local destination cannot expose the same id at Anthropic."""
        settings = _make_settings(
            LLM_PROVIDER="openai", LLM_NAME="claude-sonnet-4-6", OPENAI_BASE_URL=endpoint, ANTHROPIC_API_KEY="old"
        )
        with patch("docsgpt.core.settings.settings", settings):
            registry = ModelRegistry()
        assert registry.default_model_id is None
        assert registry.get_model("claude-sonnet-4-6") is None
        assert registry.get_model("claude-opus-4-7") is not None


# ── Misconfigured MODELS_CONFIG_DIR ──────────────────────────────────────


@pytest.mark.unit
class TestMisconfiguredOperatorDir:
    def test_missing_dir_logs_warning_and_continues(
        self, tmp_path, caplog
    ):
        bogus = tmp_path / "does-not-exist"
        s = _make_settings(MODELS_CONFIG_DIR=str(bogus))

        with caplog.at_level(logging.WARNING):
            with patch("docsgpt.core.settings.settings", s):
                reg = ModelRegistry()

        # Built-in catalog still loaded
        assert reg.get_model("docsgpt-local") is not None
        # And the operator was warned
        assert any("does not exist" in rec.message for rec in caplog.records)

    def test_path_is_a_file_logs_warning(self, tmp_path, caplog):
        afile = tmp_path / "not-a-dir.yaml"
        afile.write_text("provider: anthropic\nmodels: []")

        s = _make_settings(MODELS_CONFIG_DIR=str(afile))
        with caplog.at_level(logging.WARNING):
            with patch("docsgpt.core.settings.settings", s):
                reg = ModelRegistry()

        assert reg.get_model("docsgpt-local") is not None
        assert any("not a directory" in rec.message for rec in caplog.records)


# ── Validation: unknown provider rejected ────────────────────────────────


@pytest.mark.unit
class TestOperatorValidation:
    def test_unknown_provider_in_operator_yaml_aborts_boot(self, tmp_path):
        (tmp_path / "bogus.yaml").write_text(dedent("""
            provider: not_a_real_provider
            models:
              - id: x
                display_name: X
        """))

        s = _make_settings(MODELS_CONFIG_DIR=str(tmp_path))
        with patch("docsgpt.core.settings.settings", s):
            with pytest.raises(Exception) as exc_info:
                ModelRegistry()
        # Could be ModelYAMLError (enum check) or ValueError (registry check);
        # either way the message must surface what's wrong.
        msg = str(exc_info.value)
        assert "not_a_real_provider" in msg

    @pytest.mark.parametrize("provider", ["huggingface", "llama.cpp"])
    def test_a_removed_provider_skips_only_that_file(self, tmp_path, caplog, provider):
        """An operator YAML written for a provider DocsGPT no longer has must not stop the app from booting."""
        (tmp_path / "old.yaml").write_text(dedent(f"""
            provider: {provider}
            models:
              - id: my-old-model
                display_name: Old
        """))
        (tmp_path / "anthropic-extra.yaml").write_text(dedent("""
            provider: anthropic
            models:
              - id: claude-extra
                display_name: Extra
        """))

        s = _make_settings(ANTHROPIC_API_KEY="sk-ant", MODELS_CONFIG_DIR=str(tmp_path))
        with caplog.at_level(logging.WARNING):
            with patch("docsgpt.core.settings.settings", s):
                reg = ModelRegistry()

        assert reg.get_model("my-old-model") is None
        assert reg.get_model("claude-extra") is not None
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("old.yaml" in w and provider in w and "removed" in w for w in warnings)

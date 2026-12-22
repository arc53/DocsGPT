"""Which model answers by default, for each way a deployment is configured.

A deployment without a usable default must never borrow an endpoint from
another provider. Test the same catalogs and diagnostics startup and doctor use.
"""

from __future__ import annotations

import logging
from typing import Optional

import pytest

from docsgpt.core.model_registry import (
    ModelRegistry,
    check_model_setup,
    diagnose_model_setup,
    load_catalog_models,
    resolve_default_model_id,
)
from docsgpt.core.model_yaml import BUILTIN_MODELS_DIR, load_model_yamls
from docsgpt.core.settings import Settings


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    """Build every ``Settings`` from the test's own values only.

    Settings fields and the ``api_key_env`` variables of the built-in
    ``openai_compatible`` catalogs are read from the process environment, so
    a developer's shell must not leak into the matrix.
    """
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


def _default(settings: Settings) -> tuple[Optional[str], Optional[str]]:
    """Return ``(default model id, its provider)`` for ``settings``."""
    models = load_catalog_models(settings)
    default = resolve_default_model_id(settings, models)
    return default, (models[default].provider.value if default else None)


@pytest.mark.unit
class TestDefaultModelMatrix:
    def test_openai_with_the_generic_api_key(self, monkeypatch):
        # What ``docsgpt up --provider openai --api-key`` and the setup scripts write.
        s = _settings(monkeypatch, LLM_PROVIDER="openai", API_KEY="sk-test")
        assert _default(s) == ("gpt-5.5", "openai")

    def test_openai_with_the_generic_api_key_and_a_catalog_name(self, monkeypatch):
        s = _settings(monkeypatch, LLM_PROVIDER="openai", API_KEY="sk-test", LLM_NAME="gpt-5.4-mini")
        assert _default(s) == ("gpt-5.4-mini", "openai")

    def test_openai_with_only_the_provider_key(self, monkeypatch):
        s = _settings(monkeypatch, LLM_PROVIDER="openai", OPENAI_API_KEY="sk-test")
        assert _default(s) == ("gpt-5.5", "openai")

    def test_anthropic_with_the_generic_api_key(self, monkeypatch):
        s = _settings(monkeypatch, LLM_PROVIDER="anthropic", API_KEY="sk-ant")
        assert _default(s) == ("claude-opus-4-7", "anthropic")

    @pytest.mark.parametrize(
        ("provider", "key", "expected"),
        [
            ("anthropic", "ANTHROPIC_API_KEY", "claude-opus-4-7"),
            ("google", "GOOGLE_API_KEY", "gemini-3.1-pro-preview"),
            ("groq", "GROQ_API_KEY", "openai/gpt-oss-120b"),
            ("openrouter", "OPEN_ROUTER_API_KEY", "qwen/qwen3-coder:free"),
            ("novita", "NOVITA_API_KEY", "deepseek/deepseek-v4-pro"),
        ],
    )
    def test_only_a_provider_specific_key(self, monkeypatch, provider, key, expected):
        s = _settings(monkeypatch, LLM_PROVIDER=provider, **{key: "k"})
        assert _default(s) == (expected, provider)

    def test_several_provider_keys_follow_llm_provider(self, monkeypatch):
        s = _settings(monkeypatch, LLM_PROVIDER="openai", OPENAI_API_KEY="sk", ANTHROPIC_API_KEY="ak")
        assert _default(s) == ("gpt-5.5", "openai")

    def test_openai_compatible_catalog_key(self, monkeypatch):
        s = _settings(monkeypatch, LLM_PROVIDER="openai_compatible", DEEPSEEK_API_KEY="dk")
        assert _default(s) == ("deepseek-v4-flash", "openai_compatible")

    def test_own_openai_compatible_server(self, monkeypatch):
        s = _settings(
            monkeypatch, LLM_PROVIDER="openai", OPENAI_BASE_URL="http://localhost:11434/v1", LLM_NAME="llama3"
        )
        assert _default(s) == ("llama3", "openai_compatible")

    def test_own_server_with_several_model_names(self, monkeypatch):
        s = _settings(
            monkeypatch,
            LLM_PROVIDER="openai",
            OPENAI_BASE_URL="http://localhost:11434/v1",
            LLM_NAME="llama3, qwen2",
        )
        models = load_catalog_models(s)
        assert set(models) == {"llama3", "qwen2"}
        assert resolve_default_model_id(s, models) == "llama3"

    def test_docsgpt_default(self, monkeypatch):
        s = _settings(monkeypatch)
        assert _default(s) == ("docsgpt-local", "docsgpt")

    def test_docsgpt_stays_the_default_when_other_keys_are_set(self, monkeypatch):
        s = _settings(monkeypatch, LLM_PROVIDER="docsgpt", ANTHROPIC_API_KEY="ak")
        assert _default(s) == ("docsgpt-local", "docsgpt")

    def test_an_unregistered_llm_name_requires_a_choice(self, monkeypatch):
        s = _settings(monkeypatch, LLM_PROVIDER="openai", API_KEY="sk", LLM_NAME="gpt-4o")
        assert _default(s) == (None, None)

    @pytest.mark.parametrize("provider", ["anthropic", "opeani", "", "openai_compatible"])
    def test_no_provider_model_with_a_populated_catalog(self, monkeypatch, provider):
        s = _settings(monkeypatch, LLM_PROVIDER=provider, OPENAI_API_KEY="k")
        models = load_catalog_models(s)
        assert "gpt-5.5" in models and "docsgpt-local" not in models
        assert resolve_default_model_id(s, models) is None

    def test_an_unrelated_provider_does_not_turn_its_model_into_a_local_one(self, monkeypatch):
        s = _settings(
            monkeypatch, LLM_PROVIDER="anthropic", API_KEY="anthropic-key",
            LLM_NAME="claude-opus-4-7", OPENAI_BASE_URL="http://localhost:11434/v1",
        )
        assert _default(s) == ("claude-opus-4-7", "anthropic")

    def test_typo_and_custom_server_do_not_make_a_default(self, monkeypatch):
        s = _settings(
            monkeypatch, LLM_PROVIDER="opeani", API_KEY="k", LLM_NAME="local",
            OPENAI_BASE_URL="http://localhost:11434/v1",
        )
        assert _default(s) == (None, None)

    def test_hosted_alternative_requires_opt_in_and_does_not_supply_a_missing_default(self, monkeypatch):
        s = _settings(monkeypatch, LLM_PROVIDER="anthropic", ENABLE_HOSTED_DOCSGPT="true")
        models = load_catalog_models(s)
        assert "hosted" in models["docsgpt-local"].display_name.lower()
        assert resolve_default_model_id(s, models) is None

    def test_local_server_can_offer_hosted_as_an_explicit_alternative(self, monkeypatch):
        s = _settings(
            monkeypatch, LLM_PROVIDER="openai", OPENAI_BASE_URL="http://localhost:11434/v1",
            LLM_NAME="llama3", ENABLE_HOSTED_DOCSGPT="true",
        )
        models = load_catalog_models(s)
        assert set(models) == {"llama3", "docsgpt-local"}
        assert resolve_default_model_id(s, models) == "llama3"

    @pytest.mark.parametrize("key", ["", "  ", "None", " none "])
    def test_an_unset_compatible_key_is_not_a_credential(self, monkeypatch, key):
        s = _settings(monkeypatch, LLM_PROVIDER="openai_compatible", DEEPSEEK_API_KEY=key)
        assert _default(s) == (None, None)
        assert "deepseek-v4-flash" not in load_catalog_models(s)

    def test_template_does_not_turn_a_placeholder_into_an_openai_key(self, monkeypatch):
        from pathlib import Path

        template = Path(__file__).resolve().parents[2] / ".env-template"
        settings = Settings(_env_file=template, LLM_PROVIDER="openai")
        assert _default(settings) == (None, None)

    def test_unavailable_compatible_model_does_not_pick_another_vendor(self, monkeypatch):
        s = _settings(monkeypatch, LLM_PROVIDER="openai_compatible", DEEPSEEK_API_KEY="dk", LLM_NAME="glm-5.3")
        assert _default(s) == (None, None)

    def test_compatible_endpoints_require_an_explicit_choice(self, monkeypatch):
        s = _settings(monkeypatch, LLM_PROVIDER="openai_compatible", DEEPSEEK_API_KEY="dk", ZAI_API_KEY="zk")
        assert _default(s) == (None, None)
        assert "LLM_NAME" in _problems(s)[0].message
        s.LLM_NAME = "glm-5.3"
        assert _default(s) == ("glm-5.3", "openai_compatible")

    @pytest.mark.parametrize("url", ["https://", "localhost:11434/v1", "http://host:bad/v1", "https://[bad"])
    def test_incomplete_endpoint_does_not_make_a_local_model_usable(self, monkeypatch, url):
        s = _settings(
            monkeypatch, LLM_PROVIDER="openai", OPENAI_BASE_URL=url, LLM_NAME="llama3", ANTHROPIC_API_KEY="k"
        )
        models = load_catalog_models(s)
        assert "llama3" not in models and "claude-opus-4-7" in models
        assert resolve_default_model_id(s, models) is None
        assert "OPENAI_BASE_URL" in _problems(s)[0].message

    def test_no_local_model_name_does_not_borrow_a_catalog_endpoint(self, monkeypatch):
        s = _settings(
            monkeypatch, LLM_PROVIDER="openai_compatible", OPENAI_BASE_URL="http://localhost:11434/v1",
            DEEPSEEK_API_KEY="k",
        )
        assert _default(s) == (None, None)

    def test_disabled_default_is_unavailable(self, monkeypatch):
        s = _settings(monkeypatch, LLM_PROVIDER="openai", OPENAI_API_KEY="k", LLM_NAME="gpt-5.5")
        models = load_catalog_models(s)
        models["gpt-5.5"].enabled = False
        assert resolve_default_model_id(s, models) is None
        s.LLM_NAME = None
        assert resolve_default_model_id(s, models) not in {None, "gpt-5.5"}

    @pytest.mark.parametrize(
        ("provider", "name"),
        [
            ("anthropic", "claude-haiku-4-5"),
            ("google", "gemini-3.5-flash"),
            ("groq", "llama-3.1-8b-instant"),
            ("openrouter", "deepseek/deepseek-v3.2"),
            ("novita", "moonshotai/kimi-k2.6"),
            ("openai", "gpt-5.4-mini"),
        ],
    )
    def test_llm_name_picks_the_default_without_narrowing_the_picker(self, monkeypatch, provider, name):
        """LLM_NAME chooses the default; the provider's whole catalog stays in the picker."""
        s = _settings(monkeypatch, LLM_PROVIDER=provider, API_KEY="k", LLM_NAME=name)
        models = load_catalog_models(s)
        catalog = [c for c in load_model_yamls([BUILTIN_MODELS_DIR]) if c.provider == provider]
        expected = {m.id for c in catalog for m in c.models}
        assert {m.id for m in models.values() if m.provider.value == provider} == expected
        assert len(expected) > 1
        assert resolve_default_model_id(s, models) == name

    def test_the_singleton_uses_the_same_rules(self, monkeypatch):
        from unittest.mock import patch

        s = _settings(monkeypatch, LLM_PROVIDER="openai", API_KEY="sk-test")
        with patch("docsgpt.core.settings.settings", s):
            registry = ModelRegistry()
        assert registry.default_model_id == "gpt-5.5"


def _problems(settings: Settings) -> list:
    models = load_catalog_models(settings)
    return diagnose_model_setup(settings, models, resolve_default_model_id(settings, models))


@pytest.mark.unit
class TestDiagnostics:
    def test_a_working_setup_has_no_problems(self, monkeypatch):
        assert _problems(_settings(monkeypatch, LLM_PROVIDER="openai", API_KEY="sk")) == []

    def test_the_docsgpt_default_has_no_problems(self, monkeypatch):
        assert _problems(_settings(monkeypatch)) == []

    def test_a_provider_without_a_key_has_no_default(self, monkeypatch):
        (problem,) = _problems(_settings(monkeypatch, LLM_PROVIDER="anthropic"))
        assert problem.level == logging.ERROR
        assert "no default model" in problem.message
        assert "ANTHROPIC_API_KEY" in problem.message and "API_KEY" in problem.message

    def test_an_unknown_provider_has_no_default(self, monkeypatch):
        problems = _problems(_settings(monkeypatch, LLM_PROVIDER="ollama", LLM_NAME="llama3"))
        assert [p.level for p in problems] == [logging.ERROR]
        assert "not a known provider" in problems[0].message
        assert "OPENAI_BASE_URL" in problems[0].message

    def test_the_old_native_llama_cpp_recipe_is_flagged(self, monkeypatch):
        """``LLM_PROVIDER=llama.cpp`` never loaded a model; llama.cpp is reached through its server now."""
        from docsgpt.llm.providers import PROVIDERS_BY_NAME

        assert "llama.cpp" not in PROVIDERS_BY_NAME
        (problem,) = _problems(_settings(monkeypatch, LLM_PROVIDER="llama.cpp"))
        assert problem.level == logging.ERROR
        assert "not a known provider" in problem.message and "llama.cpp server" in problem.message

    def test_huggingface_is_not_a_provider(self, monkeypatch):
        """It had no LLM class, so its catalog model became a default that failed every answer."""
        from docsgpt.llm.providers import PROVIDERS_BY_NAME

        assert "huggingface" not in PROVIDERS_BY_NAME
        assert "huggingface" not in {c.provider for c in load_model_yamls([BUILTIN_MODELS_DIR])}
        (problem,) = _problems(_settings(monkeypatch, LLM_PROVIDER="huggingface", API_KEY="hf"))
        assert problem.level == logging.ERROR and "not a known provider" in problem.message

    def test_openai_compatible_without_a_model(self, monkeypatch):
        problems = _problems(
            _settings(monkeypatch, LLM_PROVIDER="openai_compatible", API_KEY="x", LLM_NAME="deepseek-chat")
        )
        assert len(problems) == 1 and problems[0].level == logging.ERROR
        assert "OPENAI_BASE_URL" in problems[0].message

    def test_compatible_ids_are_listed_with_the_endpoint_each_goes_to(self, monkeypatch):
        s = _settings(
            monkeypatch, LLM_PROVIDER="openai_compatible", LLM_NAME="deepseek-chat",
            DEEPSEEK_API_KEY="dk-secret", ZAI_API_KEY="zk-secret",
        )
        (problem,) = _problems(s)
        assert "deepseek-v4-flash, deepseek-v4-pro at https://api.deepseek.com/v1" in problem.message
        assert "glm-5.3 at https://api.z.ai/api/paas/v4" in problem.message
        # Alibaba's key is not set, so its models can't be chosen.
        assert "qwen3.8-max" not in problem.message
        assert "dk-secret" not in problem.message and "zk-secret" not in problem.message

    def test_compatible_ids_leave_out_disabled_models_and_secrets_in_the_address(self, monkeypatch):
        s = _settings(monkeypatch, LLM_PROVIDER="openai_compatible", LLM_NAME="nope", DEEPSEEK_API_KEY="dk")
        models = load_catalog_models(s)
        models["deepseek-v4-pro"].enabled = False
        models["deepseek-v4-flash"].base_url = "https://user:pw-secret@llm.example.com:8443/v1?key=q-secret#f-secret"
        (problem,) = diagnose_model_setup(s, models, resolve_default_model_id(s, models))
        assert "deepseek-v4-flash at https://llm.example.com:8443/v1." in problem.message
        assert "deepseek-v4-pro" not in problem.message
        assert "secret" not in problem.message

    def test_saved_hosted_choice_needs_opt_in_too(self, monkeypatch):
        s = _settings(monkeypatch, LLM_PROVIDER="openai", LLM_NAME="docsgpt-local")
        assert _default(s) == (None, None)
        assert "ENABLE_HOSTED_DOCSGPT" in _problems(s)[0].message
        s.ENABLE_HOSTED_DOCSGPT = True
        assert _default(s) == ("docsgpt-local", "docsgpt")

    def test_an_unregistered_llm_name_is_an_error(self, monkeypatch):
        (problem,) = _problems(_settings(monkeypatch, LLM_PROVIDER="openai", API_KEY="sk", LLM_NAME="gpt-4o"))
        assert problem.level == logging.ERROR
        assert "gpt-4o" in problem.message and "gpt-5.5" in problem.message

    def test_the_legacy_template_name_is_not_a_warning(self, monkeypatch):
        """``.env-template`` has long shipped ``LLM_NAME=docsgpt``; it means the hosted model."""
        assert _problems(_settings(monkeypatch, LLM_NAME="docsgpt")) == []

    def test_own_server_without_llm_name_is_an_error(self, monkeypatch):
        """Local names are required even when no key is needed."""
        s = _settings(monkeypatch, LLM_PROVIDER="openai", OPENAI_BASE_URL="http://localhost:11434/v1", LLM_NAME="None")
        (problem,) = _problems(s)
        assert problem.level == logging.ERROR
        assert "LLM_NAME" in problem.message


@pytest.mark.unit
class TestStartupCheck:
    def test_logs_an_error_even_when_an_alternative_is_available(self, monkeypatch, caplog):
        s = _settings(monkeypatch, LLM_PROVIDER="google", OPENAI_API_KEY="k")
        with caplog.at_level(logging.WARNING, logger="docsgpt.core.model_registry"):
            problems = check_model_setup(s)
        assert [p.level for p in problems] == [logging.ERROR]
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1 and "GOOGLE_API_KEY" in errors[0].getMessage()

    def test_is_quiet_for_a_working_setup(self, monkeypatch, caplog):
        s = _settings(monkeypatch, LLM_PROVIDER="openai", API_KEY="sk")
        with caplog.at_level(logging.WARNING, logger="docsgpt.core.model_registry"):
            assert check_model_setup(s) == []
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    def test_never_raises(self, monkeypatch, caplog):
        from unittest.mock import patch

        s = _settings(monkeypatch)
        with patch("docsgpt.core.model_registry.load_catalog_models", side_effect=ValueError("bad yaml")):
            with caplog.at_level(logging.ERROR, logger="docsgpt.core.model_registry"):
                assert check_model_setup(s) == []
        assert "bad yaml" in caplog.text

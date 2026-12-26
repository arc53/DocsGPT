"""Regression tests for the YAML-driven ModelRegistry.

These tests encode the contract that persisted agent / workflow /
conversation references depend on: every model id and core capability
that existed in the old ``model_configs.py`` lists must continue to be
produced by the new YAML-backed registry.

If a future YAML edit accidentally renames an id or changes a
capability, these tests fail at CI before merge — protecting agents and
workflows from silent fallback to the system default.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from docsgpt.core.model_registry import ModelRegistry
from docsgpt.core.model_yaml import (
    BUILTIN_MODELS_DIR,
    load_model_yamls,
)


# ── Per-provider expected IDs ─────────────────────────────────────────────
# Snapshot of the current built-in catalog. If you intentionally change
# what models a provider's YAML lists, update this constant in the same
# commit. The test exists to catch *unintentional* renames (e.g. a typo
# in an upstream model id) that would silently break every agent that
# references the old id.
EXPECTED_IDS = {
    "openai": {"gpt-5.5", "gpt-5.4-mini", "gpt-5.4-nano", "gpt-5.6-sol"},
    "anthropic": {
        "claude-opus-4-7",
        "claude-sonnet-4-6",
        "claude-haiku-4-5",
        "claude-fable-5",
    },
    "google": {
        "gemini-3.1-pro-preview",
        "gemini-3.5-flash",
        "gemini-3.1-flash-lite",
    },
    "groq": {
        "openai/gpt-oss-120b",
        "llama-3.3-70b-versatile",
        "llama-3.1-8b-instant",
    },
    "openrouter": {
        "qwen/qwen3-coder:free",
        "deepseek/deepseek-v3.2",
        "anthropic/claude-sonnet-4.6",
    },
    "novita": {
        "deepseek/deepseek-v4-pro",
        "moonshotai/kimi-k2.6",
        "zai-org/glm-5",
    },
    "openai_compatible": {
        "deepseek-v4-flash",
        "deepseek-v4-pro",
        "qwen3.8-max",
        "glm-5.3",
        "trustedrouter/deepseek/deepseek-v4-flash",
        "trustedrouter/anthropic/claude-sonnet-5.5",
        "trustedrouter/openai/gpt-6.2-sol",
        "trustedrouter/google/gemini-4-hydrogen",
        "trustedrouter/x-ai/grok-4.7",
        "trustedrouter/qwen/qwen4-max",
        "trustedrouter/moonshotai/kimi-k3.1-pro",
        "trustedrouter/z-ai/glm-5.4",
        "trustedrouter/mistralai/mistral-large-4",
        "trustedrouter/meta-llama/llama-4-maverick",
        "trustedrouter/minimax/minimax-m4",
    },
    "docsgpt": {"docsgpt-local"},
}

# The OCR catalog (``provider: ocr``): price records of the remote OCR
# engines. They are stored in usage rows, so a rename loses their history;
# no chat listing ever holds one (``tests/core/test_ocr_models.py``).
EXPECTED_OCR_IDS = {
    "novita/deepseek/deepseek-ocr-2",
    "deepinfra/deepseek-ai/DeepSeek-OCR",
}

# Providers whose catalog is an open extension point. ``openai_compatible``
# is the zero-Python way to add an OpenAI-shaped endpoint — copy
# ``examples/mistral.yaml.example`` next to the built-ins and it loads — so
# a fork or a deployment can legitimately have catalogs here that upstream
# does not. For these the snapshot is a floor, not an exact set: the
# built-in ids must all still be present, but extra ones are somebody's
# own provider rather than a regression. A rename, which is what this
# snapshot exists to catch, still drops an id and still fails.
EXTENSIBLE_PROVIDERS = {"openai_compatible"}


def _make_settings(**overrides):
    s = MagicMock()
    # All credential / mode flags off by default so each test opts in.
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
def _reset_registry(monkeypatch):
    ModelRegistry.reset()
    # openai_compatible catalogs read their key directly from os.environ,
    # so clear every built-in/operator catalog key to keep these tests
    # deterministic even when a developer has an ignored ``*_internal.yaml``.
    for catalog in load_model_yamls([BUILTIN_MODELS_DIR]):
        if catalog.api_key_env:
            monkeypatch.delenv(catalog.api_key_env, raising=False)
    yield
    ModelRegistry.reset()


# ── YAML schema / loader ─────────────────────────────────────────────────


def _by_provider(catalogs):
    """Group a list of catalogs by provider name. Mirrors the registry's
    own grouping; useful for asserting per-provider model sets in tests."""
    out = {}
    for c in catalogs:
        out.setdefault(c.provider, []).append(c)
    return out


@pytest.mark.unit
class TestYAMLLoader:
    def test_loader_produces_expected_provider_set(self):
        catalogs = load_model_yamls([BUILTIN_MODELS_DIR])
        providers = {c.provider for c in catalogs}
        assert providers == set(EXPECTED_IDS.keys()) | {"ocr"}

    def test_the_ocr_catalog_has_the_expected_ids(self):
        grouped = _by_provider(load_model_yamls([BUILTIN_MODELS_DIR]))
        # Local ``*_internal.yaml`` files are operator extensions, not the canonical catalog (as below).
        models = [m for c in grouped["ocr"] if not c.source_path.stem.endswith("_internal") for m in c.models]
        assert {m.id for m in models} == EXPECTED_OCR_IDS
        assert {m.kind for m in models} == {"ocr"}

    def test_each_provider_has_expected_ids(self):
        grouped = _by_provider(load_model_yamls([BUILTIN_MODELS_DIR]))
        for provider, expected in EXPECTED_IDS.items():
            # Local ``*_internal.yaml`` files are intentionally gitignored
            # operator extensions, not part of the canonical catalog snapshot.
            canonical = [
                c
                for c in grouped[provider]
                if not (
                    c.source_path
                    and c.source_path.stem.endswith("_internal")
                )
            ]
            actual = {m.id for c in canonical for m in c.models}
            if provider in EXTENSIBLE_PROVIDERS:
                missing = expected - actual
                assert not missing, (
                    f"{provider}: built-in ids missing from the catalog: {missing}"
                )
            else:
                assert actual == expected, (
                    f"{provider}: expected {expected}, got {actual}"
                )

    def test_attachment_alias_image_expands_to_five_mime_types(self):
        grouped = _by_provider(load_model_yamls([BUILTIN_MODELS_DIR]))
        # OpenAI uses `attachments: [image]` in its defaults block.
        for c in grouped["openai"]:
            for m in c.models:
                assert "image/png" in m.capabilities.supported_attachment_types
                assert "image/jpeg" in m.capabilities.supported_attachment_types
                assert "image/webp" in m.capabilities.supported_attachment_types
                assert len(m.capabilities.supported_attachment_types) == 5

    def test_attachment_alias_pdf_plus_image_for_google(self):
        grouped = _by_provider(load_model_yamls([BUILTIN_MODELS_DIR]))
        for c in grouped["google"]:
            for m in c.models:
                assert "application/pdf" in m.capabilities.supported_attachment_types
                assert "image/png" in m.capabilities.supported_attachment_types
                assert len(m.capabilities.supported_attachment_types) == 6

    def test_per_model_context_window_overrides_provider_default(self):
        grouped = _by_provider(load_model_yamls([BUILTIN_MODELS_DIR]))
        openai = {m.id: m for c in grouped["openai"] for m in c.models}
        # Provider default is 400_000; gpt-5.5 overrides to 1_050_000.
        assert openai["gpt-5.4-mini"].capabilities.context_window == 400_000
        assert openai["gpt-5.5"].capabilities.context_window == 1_050_000

    def test_prompt_cache_breakpoints_is_opt_in_per_model(self):
        grouped = _by_provider(load_model_yamls([BUILTIN_MODELS_DIR]))
        openai = {m.id: m for c in grouped["openai"] for m in c.models}
        # GPT-5.6+ caches only at breakpoints; gpt-5.5 rejects the field.
        assert openai["gpt-5.6-sol"].capabilities.prompt_cache_breakpoints is True
        assert openai["gpt-5.5"].capabilities.prompt_cache_breakpoints is False


# ── Registry × settings: every documented .env permutation ───────────────


@pytest.mark.unit
class TestRegistryPermutations:
    def test_openai_only(self):
        s = _make_settings(OPENAI_API_KEY="sk-test", LLM_PROVIDER="openai")
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        ids = {m.id for m in reg.get_all_models()}
        assert ids == EXPECTED_IDS["openai"]

    def test_structured_output_is_on_unless_a_model_turns_it_off(self) -> None:
        """A model without the flag supports structured output; an explicit false still wins."""
        s = _make_settings(GROQ_API_KEY="gsk-test", LLM_PROVIDER="groq", ENABLE_HOSTED_DOCSGPT=True)
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        caps = {m.id: m.capabilities.supports_structured_output for m in reg.get_all_models()}
        assert caps["docsgpt-local"] is True
        assert caps["openai/gpt-oss-120b"] is True
        assert caps["llama-3.3-70b-versatile"] is False

    def test_a_model_and_catalog_without_the_flag_support_structured_output(self, tmp_path) -> None:
        """Neither the model nor the catalog defaults naming the flag resolves to True."""
        (tmp_path / "bare.yaml").write_text(
            "provider: openai_compatible\n"
            "display_provider: bare\n"
            "base_url: http://localhost:9999/v1\n"
            "api_key_env: BARE_KEY\n"
            "models:\n"
            "  - id: bare-model\n"
            "    display_name: Bare\n"
        )
        catalogs = load_model_yamls([tmp_path])
        model = next(m for c in catalogs for m in c.models if m.id == "bare-model")
        assert model.capabilities.supports_structured_output is True

    def test_openai_base_url_replaces_catalog_with_dynamic(self):
        s = _make_settings(
            OPENAI_BASE_URL="http://localhost:11434/v1",
            OPENAI_API_KEY="sk-test",
            LLM_PROVIDER="openai",
            LLM_NAME="llama3,gemma",
        )
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        ids = {m.id for m in reg.get_all_models()}
        # Custom local endpoint suppresses both the openai catalog AND
        # the docsgpt model (matching legacy behavior).
        assert ids == {"llama3", "gemma"}

    def test_anthropic_only(self):
        s = _make_settings(ANTHROPIC_API_KEY="sk-ant")
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        ids = {m.id for m in reg.get_all_models()}
        assert ids == EXPECTED_IDS["anthropic"] | EXPECTED_IDS["docsgpt"]

    def test_anthropic_via_llm_provider_with_llm_name(self):
        # LLM_NAME picks the default model only: with just API_KEY set,
        # the picker still lists the whole Anthropic catalog.
        s = _make_settings(
            LLM_PROVIDER="anthropic", API_KEY="key", LLM_NAME="claude-haiku-4-5"
        )
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        anthropic_ids = {
            m.id for m in reg.get_all_models() if m.provider.value == "anthropic"
        }
        assert anthropic_ids == EXPECTED_IDS["anthropic"]
        assert reg.default_model_id == "claude-haiku-4-5"

    def test_google_only(self):
        s = _make_settings(GOOGLE_API_KEY="g-test")
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        ids = {m.id for m in reg.get_all_models()}
        assert ids == EXPECTED_IDS["google"] | EXPECTED_IDS["docsgpt"]

    def test_groq_only(self):
        s = _make_settings(GROQ_API_KEY="g-test")
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        ids = {m.id for m in reg.get_all_models()}
        assert ids == EXPECTED_IDS["groq"] | EXPECTED_IDS["docsgpt"]

    def test_openrouter_only(self):
        s = _make_settings(OPEN_ROUTER_API_KEY="or-test")
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        ids = {m.id for m in reg.get_all_models()}
        assert ids == EXPECTED_IDS["openrouter"] | EXPECTED_IDS["docsgpt"]

    def test_novita_only(self):
        s = _make_settings(NOVITA_API_KEY="n-test")
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        ids = {m.id for m in reg.get_all_models()}
        assert ids == EXPECTED_IDS["novita"] | EXPECTED_IDS["docsgpt"]

    def test_no_credentials_only_docsgpt(self):
        s = _make_settings()
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        ids = {m.id for m in reg.get_all_models()}
        assert ids == EXPECTED_IDS["docsgpt"]

    def test_trustedrouter_leaves_other_providers_alone(self, monkeypatch):
        monkeypatch.setenv("TRUSTEDROUTER_API_KEY", "tr-test")
        s = _make_settings(OPEN_ROUTER_API_KEY="or-test")
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        models = [m for m in reg.get_all_models() if m.display_provider == "trustedrouter"]
        assert {m.id for m in models} == {
            i for i in EXPECTED_IDS["openai_compatible"] if i.startswith("trustedrouter/")
        }
        for m in models:
            assert m.id == f"trustedrouter/{m.upstream_model_id}"
            assert m.base_url == "https://api.trustedrouter.com/v1"
            assert m.api_key == "tr-test"
        assert EXPECTED_IDS["openrouter"] <= {m.id for m in reg.get_all_models()}

    def test_everything_set(self, monkeypatch):
        # Every openai_compatible catalog reads its own key from the
        # environment, so each needs one here for "everything" to mean it.
        monkeypatch.setenv("DEEPSEEK_API_KEY", "x")
        monkeypatch.setenv("DASHSCOPE_API_KEY", "x")
        monkeypatch.setenv("ZAI_API_KEY", "x")
        monkeypatch.setenv("TRUSTEDROUTER_API_KEY", "x")
        s = _make_settings(
            OPENAI_API_KEY="x",
            ANTHROPIC_API_KEY="x",
            GOOGLE_API_KEY="x",
            GROQ_API_KEY="x",
            OPEN_ROUTER_API_KEY="x",
            NOVITA_API_KEY="x",
            OPENAI_API_BASE="x",
        )
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        ids = {m.id for m in reg.get_all_models()}
        all_expected = set()
        for v in EXPECTED_IDS.values():
            all_expected |= v
        assert ids == all_expected


# ── Default model resolution ─────────────────────────────────────────────


@pytest.mark.unit
class TestDefaultModelResolution:
    def test_llm_name_picks_default(self):
        s = _make_settings(
            ANTHROPIC_API_KEY="sk-ant", LLM_NAME="claude-opus-4-7"
        )
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        assert reg.default_model_id == "claude-opus-4-7"

    def test_no_default_when_no_match(self):
        s = _make_settings(LLM_PROVIDER="invalid", OPENAI_API_KEY="sk")
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        assert reg.default_model_id is None


# ── Forward-compat: user_id parameter is accepted everywhere ─────────────


@pytest.mark.unit
class TestUserIdForwardCompat:
    def test_lookup_methods_accept_user_id(self):
        s = _make_settings(OPENAI_API_KEY="sk-test")
        with patch("docsgpt.core.settings.settings", s):
            reg = ModelRegistry()
        # All lookup methods must accept user_id (currently ignored,
        # reserved for end-user BYOM).
        assert reg.get_model("gpt-5.5", user_id="alice") is not None
        assert len(reg.get_all_models(user_id="alice")) > 0
        assert len(reg.get_enabled_models(user_id="alice")) > 0
        assert reg.model_exists("gpt-5.5", user_id="alice") is True


@pytest.mark.unit
class TestSendReasoningContent:
    """``send_reasoning_content``: whether stored thoughts go back as ``reasoning_content``."""

    def test_defaults_to_sending_it(self, tmp_path) -> None:
        (tmp_path / "bare.yaml").write_text(
            "provider: openai_compatible\napi_key_env: BARE_KEY\nbase_url: https://example.test/v1\n"
            "models:\n  - id: bare-model\n"
        )
        (catalog,) = load_model_yamls([tmp_path])
        assert catalog.models[0].capabilities.send_reasoning_content is True

    def test_a_model_overrides_the_catalog_default(self, tmp_path) -> None:
        (tmp_path / "mixed.yaml").write_text(
            "provider: openai_compatible\napi_key_env: MIXED_KEY\nbase_url: https://example.test/v1\n"
            "defaults:\n  send_reasoning_content: false\n"
            "models:\n  - id: refuses\n  - id: accepts\n    send_reasoning_content: true\n"
        )
        (catalog,) = load_model_yamls([tmp_path])
        caps = {m.id: m.capabilities.send_reasoning_content for m in catalog.models}
        assert caps == {"refuses": False, "accepts": True}

    def test_the_mistral_example_turns_it_off(self, tmp_path) -> None:
        # Mistral refuses an assistant message carrying reasoning_content, so
        # a copy of the example must work as it stands.
        example = BUILTIN_MODELS_DIR / "examples" / "mistral.yaml.example"
        (tmp_path / "mistral.yaml").write_text(example.read_text())
        (catalog,) = load_model_yamls([tmp_path])
        assert catalog.models
        assert all(m.capabilities.send_reasoning_content is False for m in catalog.models)


@pytest.mark.unit
class TestResponsesStore:
    """``responses_store``: a model can opt out of store-mode Responses chaining."""

    def test_defaults_to_following_the_setting(self, tmp_path) -> None:
        (tmp_path / "bare.yaml").write_text(
            "provider: openai_compatible\napi_key_env: BARE_KEY\nbase_url: https://example.test/v1\n"
            "models:\n  - id: bare-model\n"
        )
        (catalog,) = load_model_yamls([tmp_path])
        assert catalog.models[0].capabilities.responses_store is True

    def test_a_model_turns_it_off(self, tmp_path) -> None:
        (tmp_path / "mixed.yaml").write_text(
            "provider: openai_compatible\napi_key_env: MIXED_KEY\nbase_url: https://example.test/v1\n"
            "defaults:\n  api_flavor: responses\n"
            "models:\n  - id: chains\n  - id: unchained\n    responses_store: false\n"
        )
        (catalog,) = load_model_yamls([tmp_path])
        caps = {m.id: m.capabilities.responses_store for m in catalog.models}
        assert caps == {"chains": True, "unchained": False}

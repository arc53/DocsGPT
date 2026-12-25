"""``hidden: true`` in a model YAML: no longer offered, still runs for whatever already names it."""

from __future__ import annotations

from pathlib import Path
from textwrap import dedent

import pytest
import yaml

from docsgpt.core.model_registry import (
    ModelRegistry,
    diagnose_model_setup,
    load_catalog_models,
    resolve_default_model_id,
)
from docsgpt.core.model_utils import get_provider_from_model_id, model_is_usable, resolve_task_model_id
from docsgpt.core.model_yaml import BUILTIN_MODELS_DIR, load_model_yamls
from docsgpt.core.settings import Settings
from docsgpt.llm.llm_creator import LLMCreator, ModelNotAvailableError


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    """Keep a developer's shell and an earlier test's registry out of the catalog."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name, raising=False)
    for catalog in load_model_yamls([BUILTIN_MODELS_DIR]):
        if catalog.api_key_env:
            monkeypatch.delenv(catalog.api_key_env, raising=False)
    ModelRegistry.reset()
    yield
    ModelRegistry.reset()


def _operator_yaml(directory: Path, *models: dict, name: str = "acme", **fields: str) -> str:
    """Write one keyless ``openai_compatible`` catalog and return its directory."""
    catalog = {"provider": "openai_compatible", "base_url": "https://models.acme.test/v1", **fields}
    (directory / f"{name}.yaml").write_text(yaml.safe_dump({**catalog, "models": list(models)}))
    return str(directory)


def _registry(monkeypatch, **values: str) -> ModelRegistry:
    """The process registry for the settings ``values`` describe."""
    values = {"LLM_PROVIDER": "openai_compatible", **values}
    monkeypatch.setattr("docsgpt.core.settings.settings", _settings(monkeypatch, **values))
    ModelRegistry.reset()
    return ModelRegistry.get_instance()


def _fallback_id(registry: ModelRegistry) -> str | None:
    """The id of the global fallback under the settings now in the environment."""
    model = registry.get_global_fallback_model(Settings(_env_file=None))
    return model.id if model else None


def _settings(monkeypatch, **values: str) -> Settings:
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return Settings(_env_file=None)


def _ids(models) -> set[str]:
    return {m.id for m in models}


NEW = {"id": "acme-2"}
OLD = {"id": "acme-1", "hidden": True}


@pytest.mark.unit
class TestListing:
    def test_a_hidden_model_is_registered_but_not_offered(self, tmp_path, monkeypatch):
        registry = _registry(monkeypatch, MODELS_CONFIG_DIR=_operator_yaml(tmp_path, OLD, NEW))
        assert "acme-2" in _ids(registry.get_enabled_models())
        assert "acme-1" not in _ids(registry.get_enabled_models(user_id=None))
        assert _ids(registry.get_hidden_models()) == {"acme-1"}
        assert registry.get_model("acme-1").hidden is True

    def test_models_are_not_hidden_by_default(self, tmp_path, monkeypatch):
        registry = _registry(monkeypatch, MODELS_CONFIG_DIR=_operator_yaml(tmp_path, NEW))
        assert registry.get_model("acme-2").hidden is False
        assert registry.get_hidden_models() == []

    def test_disabled_wins_over_hidden(self, tmp_path, monkeypatch):
        directory = _operator_yaml(tmp_path, {**OLD, "enabled": False}, NEW)
        registry = _registry(monkeypatch, MODELS_CONFIG_DIR=directory)
        assert "acme-1" not in _ids(registry.get_enabled_models())
        assert registry.get_hidden_models() == []
        assert not model_is_usable("acme-1")
        with pytest.raises(ModelNotAvailableError):
            LLMCreator.create_llm(
                "openai_compatible", api_key=None, user_api_key=None, decoded_token=None, model_id="acme-1"
            )

    def test_an_operator_file_can_hide_a_builtin_model(self, tmp_path, monkeypatch):
        (tmp_path / "openai.yaml").write_text(dedent("""
            provider: openai
            models:
              - id: gpt-5.4-mini
                hidden: true
        """))
        registry = _registry(
            monkeypatch, LLM_PROVIDER="openai", OPENAI_API_KEY="sk-test", MODELS_CONFIG_DIR=str(tmp_path)
        )
        assert "gpt-5.4-mini" not in _ids(registry.get_enabled_models())
        assert _ids(registry.get_hidden_models()) == {"gpt-5.4-mini"}


@pytest.mark.unit
class TestRunning:
    def test_a_saved_hidden_model_still_runs(self, tmp_path, monkeypatch):
        _registry(monkeypatch, MODELS_CONFIG_DIR=_operator_yaml(tmp_path, OLD, NEW))
        assert model_is_usable("acme-1")
        assert get_provider_from_model_id("acme-1") == "openai_compatible"
        llm = LLMCreator.create_llm(
            "openai_compatible", api_key=None, user_api_key=None, decoded_token=None, model_id="acme-1"
        )
        assert llm.model_id == "acme-1"

    def test_a_stored_hidden_task_model_still_runs(self, tmp_path, monkeypatch):
        _registry(monkeypatch, MODELS_CONFIG_DIR=_operator_yaml(tmp_path, OLD, NEW), LLM_NAME="acme-2")
        assert resolve_task_model_id("alice", "acme-1", None) == "acme-1"
        assert resolve_task_model_id(None, None, "acme-1") == "acme-1"

    def test_a_hidden_model_can_be_the_global_fallback(self, tmp_path, monkeypatch):
        registry = _registry(
            monkeypatch,
            MODELS_CONFIG_DIR=_operator_yaml(tmp_path, OLD, NEW),
            FALLBACK_LLM_PROVIDER="openai_compatible",
            FALLBACK_LLM_NAME="acme-1",
        )
        assert _fallback_id(registry) == "acme-1"

    def test_a_dedicated_fallback_key_enables_a_hidden_model(self, tmp_path, monkeypatch):
        (tmp_path / "openai.yaml").write_text("provider: openai\nmodels:\n  - {id: gpt-5.4-mini, hidden: true}\n")
        registry = _registry(
            monkeypatch,
            LLM_PROVIDER="docsgpt",
            MODELS_CONFIG_DIR=str(tmp_path),
            FALLBACK_LLM_PROVIDER="openai",
            FALLBACK_LLM_NAME="gpt-5.4-mini",
            FALLBACK_LLM_API_KEY="sk-backup",
        )
        assert _fallback_id(registry) == "gpt-5.4-mini"
        assert registry.get_hidden_models() == []


@pytest.mark.unit
class TestDefaultModel:
    def test_an_automatic_default_skips_hidden_models(self, tmp_path, monkeypatch):
        registry = _registry(monkeypatch, MODELS_CONFIG_DIR=_operator_yaml(tmp_path, OLD, NEW))
        assert registry.default_model_id == "acme-2"

    def test_hiding_one_endpoints_models_does_not_choose_the_other(self, tmp_path, monkeypatch):
        # Both still run, so where prompts go stays the operator's explicit choice.
        _operator_yaml(tmp_path, OLD, name="old", base_url="https://old.acme.test/v1")
        directory = _operator_yaml(tmp_path, NEW)
        assert _registry(monkeypatch, MODELS_CONFIG_DIR=directory).default_model_id is None
        assert _registry(monkeypatch, MODELS_CONFIG_DIR=directory, LLM_NAME="acme-2").default_model_id == "acme-2"

    def test_a_named_hidden_model_is_the_default_and_is_offered(self, tmp_path, monkeypatch):
        directory = _operator_yaml(tmp_path, OLD, NEW)
        registry = _registry(monkeypatch, MODELS_CONFIG_DIR=directory, LLM_NAME="acme-1")
        assert registry.default_model_id == "acme-1"
        # A default no list carries could not be selected in a chat.
        assert "acme-1" in _ids(registry.get_enabled_models())
        assert registry.get_hidden_models() == []

    def test_only_hidden_models_leave_no_default_and_doctor_says_why(self, tmp_path, monkeypatch):
        settings = _settings(
            monkeypatch, LLM_PROVIDER="openai_compatible", MODELS_CONFIG_DIR=_operator_yaml(tmp_path, OLD)
        )
        models = load_catalog_models(settings)
        default = resolve_default_model_id(settings, models)
        assert default is None
        (problem,) = diagnose_model_setup(settings, models, default)
        assert "hidden" in problem.message
        assert "LLM_NAME" in problem.message

    @pytest.mark.parametrize("provider", ["openai", "openai_compatible"])
    def test_doctor_does_not_suggest_hidden_ids(self, tmp_path, monkeypatch, provider):
        extra = {} if provider == "openai_compatible" else {"base_url": "https://api.openai.com/v1"}
        settings = _settings(
            monkeypatch,
            LLM_PROVIDER=provider,
            OPENAI_API_KEY="sk-test",
            LLM_NAME="acme-3",
            MODELS_CONFIG_DIR=_operator_yaml(tmp_path, OLD, NEW, **{"provider": provider, **extra}),
        )
        (problem,) = diagnose_model_setup(settings, load_catalog_models(settings), None)
        assert "Available ids include" in problem.message
        assert "acme-1" not in problem.message

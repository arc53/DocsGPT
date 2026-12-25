"""Generic provider for OpenAI-wire-compatible endpoints.

Each ``openai_compatible`` YAML file describes one logical endpoint
(Mistral, Together, Fireworks, Ollama, ...) with its own
``api_key_env`` and ``base_url``. Multiple files can coexist; the
plugin produces one set of models per file, each pre-configured with
the right credentials and URL.

The plugin also handles the **legacy** ``OPENAI_BASE_URL`` + ``LLM_NAME``
local-endpoint pattern that previously lived in ``OpenAIProvider``. That
path generates models dynamically from ``LLM_NAME``, using
``OPENAI_BASE_URL`` and ``OPENAI_API_KEY`` as the endpoint config.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, List, Optional

from docsgpt.core.model_settings import (
    AvailableModel,
    ModelCapabilities,
    ModelProvider,
)
from docsgpt.core.settings._shared import normalize_secret
from docsgpt.llm.credential_scope import valid_model_endpoint
from docsgpt.llm.openai import OpenAILLM
from docsgpt.llm.providers.base import Provider

if TYPE_CHECKING:
    from docsgpt.core.model_yaml import ProviderCatalog
    from docsgpt.core.settings import Settings

logger = logging.getLogger(__name__)


def local_model_names(settings: Settings) -> List[str]:
    """Return the names reserved for an explicitly configured server, even if its URL needs repair."""
    if settings.LLM_PROVIDER not in ("openai", "openai_compatible", "docsgpt") or not settings.OPENAI_BASE_URL:
        return []
    return [name.strip() for name in (settings.LLM_NAME or "").split(",") if name.strip()]


class OpenAICompatibleProvider(Provider):
    name = "openai_compatible"
    llm_class = OpenAILLM

    def get_api_key(self, settings) -> Optional[str]:
        # Per-model: each catalog supplies its own ``api_key_env``. There
        # is no single plugin-wide key. LLMCreator reads the per-model
        # ``api_key`` set during catalog materialization.
        return None

    def is_enabled(self, settings) -> bool:
        # Concrete enablement happens per catalog (in ``get_models``).
        # Returning True lets the registry call ``get_models`` so we can
        # decide per-file whether to contribute models.
        return True

    def get_models(self, settings: Settings, catalogs: List[ProviderCatalog]) -> List[AvailableModel]:
        """Materialize each catalog and add local names that no catalog already claims."""
        out: List[AvailableModel] = []

        for catalog in catalogs:
            out.extend(self._materialize_yaml_catalog(catalog))

        if valid_model_endpoint(settings.OPENAI_BASE_URL):
            declared = {model.id for catalog in catalogs for model in catalog.models}
            names = [name for name in local_model_names(settings) if name not in declared]
            if names:
                out.extend(self._materialize_legacy_local_endpoint(settings, names))

        return out

    def _materialize_yaml_catalog(self, catalog) -> List[AvailableModel]:
        """Resolve one openai_compatible YAML into ready-to-dispatch models.

        Skipped (with an INFO-level log) if a named ``api_key_env`` resolves to
        nothing — no point publishing models the user can't actually
        call. INFO rather than WARNING because operators may legitimately
        drop multiple provider YAMLs as templates and only set the env
        vars for the ones they actually use; a missing key is ambiguous,
        not necessarily a misconfig.

        A YAML without ``api_key_env`` describes a server that takes no key
        (Ollama, llama.cpp, vLLM): its models are always published and are
        sent no key at dispatch.

        Args:
            catalog: One parsed ``openai_compatible`` YAML file.

        Returns:
            The catalog's models with their endpoint and key, or none for a missing endpoint.
        """
        if not valid_model_endpoint(catalog.base_url):
            logger.error("Skipping %s: openai_compatible needs a complete HTTP(S) base_url.", catalog.source_path)
            return []
        api_key: Optional[str] = None
        if catalog.api_key_env:
            api_key = normalize_secret(os.environ.get(catalog.api_key_env))
        if catalog.api_key_env and not api_key:
            logger.info(
                "openai_compatible catalog %s skipped: env var %s is not set",
                catalog.source_path,
                catalog.api_key_env,
            )
            return []

        out: List[AvailableModel] = []
        for m in catalog.models:
            out.append(self._with_endpoint(m, catalog.base_url, api_key))
        return out

    def _materialize_legacy_local_endpoint(self, settings: Settings, names: List[str]) -> List[AvailableModel]:
        """Generate AvailableModels from ``LLM_NAME`` for the legacy
        ``OPENAI_BASE_URL`` deployment pattern (Ollama, LM Studio, ...).

        Preserves the historical ``provider="openai"`` display behavior
        by setting ``display_provider="openai"``.
        """
        from docsgpt.core.model_yaml import resolve_attachment_alias

        attachments = resolve_attachment_alias("image")
        api_key = settings.OPENAI_API_KEY or settings.API_KEY
        out: List[AvailableModel] = []
        for model_name in names:
            out.append(
                AvailableModel(
                    id=model_name,
                    provider=ModelProvider.OPENAI_COMPATIBLE,
                    display_name=model_name,
                    description=f"Custom OpenAI-compatible model at {settings.OPENAI_BASE_URL}",
                    base_url=settings.OPENAI_BASE_URL,
                    capabilities=ModelCapabilities(
                        supports_tools=True,
                        supported_attachment_types=attachments,
                    ),
                    api_key=api_key,
                    keyless=not api_key,
                    display_provider="openai",
                )
            )
        return out

    @staticmethod
    def _with_endpoint(
        model: AvailableModel, base_url: str, api_key: Optional[str]
    ) -> AvailableModel:
        """Return a copy of ``model`` carrying the catalog's endpoint config.

        The catalog-level ``base_url`` is the default; an explicit
        per-model ``base_url`` in the YAML wins unless it is blank.
        """
        return AvailableModel(
            id=model.id,
            provider=model.provider,
            display_name=model.display_name,
            description=model.description,
            capabilities=model.capabilities,
            enabled=model.enabled,
            hidden=model.hidden,
            base_url=model.base_url if (model.base_url or "").strip() else base_url,
            display_provider=model.display_provider,
            upstream_model_id=model.upstream_model_id,
            source=model.source,
            api_key=api_key,
            keyless=not api_key,
        )

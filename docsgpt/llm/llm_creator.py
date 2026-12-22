import uuid
from typing import TYPE_CHECKING, Any, Optional, Tuple

from docsgpt.core.model_settings import AvailableModel, ModelProvider
from docsgpt.llm.credential_scope import provider_endpoint, valid_model_endpoint
from docsgpt.llm.providers import PROVIDERS_BY_NAME, Provider

if TYPE_CHECKING:
    from docsgpt.core.settings import Settings
    from docsgpt.llm.base import BaseLLM


class ModelNotAvailableError(ValueError):
    """The requested model cannot be dispatched to an enabled destination."""

    def __init__(self, model_id: Optional[str], reason: str = "") -> None:
        message = f"Model {model_id!r} is not available" if model_id else "No model is available"
        super().__init__(f"{message}{': ' + reason if reason else '.'}")
        self.model_id = model_id


def _is_custom_model_id(model_id: str) -> bool:
    """True for ids shaped like a user's custom-model record (a UUID)."""
    try:
        uuid.UUID(str(model_id))
    except ValueError:
        return False
    return True


def _resolve_model(
    model_id: str, user_id: Optional[str], *, global_fallback: bool
) -> AvailableModel:
    """Resolve a chat model in its owner's account, including the operator's explicit backup.

    Only FALLBACK_LLM_NAME can name a model outside the catalog, and only at a provider with its own
    endpoint. Neither a saved provider string nor a user's missing custom record grants that exception.

    Raises:
        ModelNotAvailableError: The id is absent, disabled or reserved for OCR.
    """
    from docsgpt.core.model_registry import ModelRegistry

    registry = ModelRegistry.get_instance()
    model = registry.get_dispatch_model(model_id, user_id=user_id)
    if model is not None:
        if not model.enabled:
            raise ModelNotAvailableError(model_id, "it is disabled. Choose another enabled model.")
        return model
    if registry.is_ocr_model(model_id):
        raise ModelNotAvailableError(model_id, "it is an OCR model and cannot answer a chat.")
    if global_fallback and not _is_custom_model_id(model_id) and model_id not in ("docsgpt", "docsgpt-local"):
        settings = _settings()
        name = (settings.FALLBACK_LLM_PROVIDER or "").lower()
        endpoint = provider_endpoint(name, settings)
        if settings.FALLBACK_LLM_NAME == model_id and valid_model_endpoint(endpoint):
            return AvailableModel(id=model_id, provider=ModelProvider(name), display_name=model_id, base_url=endpoint)
    raise ModelNotAvailableError(model_id, "choose an enabled model or ask your administrator to restore it.")


def _dispatch_key(model: AvailableModel, plugin: Provider, *, global_fallback: bool) -> Optional[str]:
    """Return the key belonging to this destination. Keyless compatible servers take no deployment key.

    Raises:
        ModelNotAvailableError: The provider, endpoint or its credentials are unavailable.
    """
    from docsgpt.core.model_registry import is_custom_source

    settings = _settings()
    if model.base_url is not None and not valid_model_endpoint(model.base_url):
        raise ModelNotAvailableError(model.id, "its endpoint is invalid.")
    if is_custom_source(model) and plugin.name != "openai_compatible":
        raise ModelNotAvailableError(model.id, "its custom provider is unsupported.")
    if model.hosted_docsgpt and not PROVIDERS_BY_NAME["docsgpt"].is_enabled(settings):
        raise ModelNotAvailableError(model.id, "hosted DocsGPT is disabled.")
    if plugin.name == "docsgpt":
        return None
    if plugin.name == "openai_compatible":
        if not model.base_url:
            raise ModelNotAvailableError(model.id, "its endpoint is missing.")
        if (is_custom_source(model) or not model.keyless) and not (model.api_key or "").strip():
            raise ModelNotAvailableError(model.id, "it has no usable API key. Check the model settings.")
        if is_custom_source(model) and not (model.upstream_model_id or "").strip():
            raise ModelNotAvailableError(model.id, "it has no upstream model id.")
        return model.api_key

    # A saved provider or a key copied from another call must never override this model's own provider.
    key = model.api_key
    if global_fallback and plugin.name == (settings.FALLBACK_LLM_PROVIDER or "").lower():
        key = key or settings.FALLBACK_LLM_API_KEY
    key = key or plugin.get_api_key(settings)
    if not key or not key.strip():
        raise ModelNotAvailableError(model.id, "its provider has no usable API key.")
    return key


class LLMCreator:
    @classmethod
    def create_llm(
        cls,
        type: Optional[str],
        api_key: Optional[str],
        user_api_key: Optional[str],
        decoded_token: Optional[dict],
        model_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        backup_models: Optional[list[str]] = None,
        model_user_id: Optional[str] = None,
        *args: Any,
        stateless: bool = False,
        global_fallback: bool = False,
        **kwargs: Any,
    ) -> "BaseLLM":
        """Build a client from the selected model and its owner's current credentials.

        ``stateless`` marks an instance for one-shot calls: it never chains
        them through the provider (``previous_response_id``) nor stores them
        there, so reusing it never bills one call for the ones before it.

        ``model_user_id`` is the BYOM-resolution scope. Defaults to
        ``decoded_token['sub']`` (the caller). Pass it explicitly when
        the model record belongs to a *different* user — most notably
        for shared-agent dispatch, where the agent's stored
        ``default_model_id`` is the owner's BYOM UUID but
        ``decoded_token`` represents the caller.

        Resolve the model before consulting any provider hint. Callers may hold an old provider
        or key, including one saved before the operator changed the hosted model policy. Only a
        global fallback configured by the operator can use an unlisted model at a fixed endpoint.

        Raises:
            ModelNotAvailableError: No enabled model, complete endpoint or matching credential is available.
        """
        from docsgpt.core.model_registry import is_custom_source
        from docsgpt.security.safe_url import (
            UnsafeUserUrlError,
            pinned_httpx_client,
            validate_user_base_url,
        )

        if not isinstance(model_id, str) or not model_id.strip():
            if type and str(type).lower() not in PROVIDERS_BY_NAME:
                raise ModelNotAvailableError(None, f"No LLM class found for type {type}. Choose an enabled model.")
            raise ModelNotAvailableError(None, "dispatch needs a model id. Choose a model or configure a default.")
        if model_user_id is None and isinstance(decoded_token, dict):
            model_user_id = decoded_token.get("sub")
        model = _resolve_model(model_id, model_user_id, global_fallback=global_fallback)
        plugin = PROVIDERS_BY_NAME.get(getattr(model.provider, "value", model.provider))
        if plugin is None or plugin.llm_class is None:
            raise ModelNotAvailableError(model_id, "its provider is unavailable.")
        api_key = _dispatch_key(model, plugin, global_fallback=global_fallback)
        base_url = model.base_url
        if is_custom_source(model):
            # Check again at dispatch and pin the socket to the validated address. A person or team
            # can change their endpoint, and a previously safe hostname can resolve differently now.
            try:
                validate_user_base_url(base_url)
                kwargs["http_client"] = pinned_httpx_client(base_url)
            except UnsafeUserUrlError as exc:
                raise ModelNotAvailableError(model_id, "Refusing to dispatch to an unsafe endpoint.") from exc

        # Forward model_user_id so backup/fallback resolves under the
        # owner's scope on shared-agent dispatch.
        llm = plugin.llm_class(
            api_key,
            user_api_key,
            decoded_token=decoded_token,
            model_id=model.upstream_model_id or model.id,
            agent_id=agent_id,
            base_url=base_url,
            backup_models=backup_models,
            model_user_id=model_user_id,
            capabilities=model.capabilities,
            *args,
            **kwargs,
        )
        # llm.model_id is the upstream name (BYOM resolves it above); stamp
        # the canonical id (UUID for BYOM) separately for token_usage.
        llm._canonical_model_id = model_id
        llm.stateless = bool(stateless)
        # The provider plugin that built it: ``openai_compatible`` endpoints
        # run through the OpenAI client, so the class alone cannot name them
        # in traces (see ``docsgpt.tracing.llm.llm_provider``).
        llm._provider_plugin = plugin.name
        # Calls to a custom model (a person's or a team's own key) are recorded at $0 (see ``docsgpt/usage.py``).
        llm._is_byom = is_custom_source(model)
        return llm


def create_stateless_llm(
    model_id: Optional[str], user_id: Optional[str], *, source: str, request_id: Optional[str]
) -> Tuple[Any, str]:
    """A one-shot LLM for a background task, run under ``user_id`` and billed to them as ``source``.

    Args:
        model_id: The model's registry id, or None to use the configured default.
        user_id: Whose models resolve and who is billed; None for no user.
        source: The ``token_usage.source`` of its calls.
        request_id: The ``token_usage`` request id of its calls.

    Returns:
        ``(llm, provider)``: the stateless LLM and the provider it was built for.
    """
    from docsgpt.core.model_utils import get_api_key_for_provider, get_default_model_id, get_provider_from_model_id

    model_id = model_id or get_default_model_id()
    provider = get_provider_from_model_id(model_id, user_id=user_id) if model_id else None
    llm = LLMCreator.create_llm(
        provider,
        api_key=get_api_key_for_provider(provider),
        user_api_key=None,
        decoded_token={"sub": user_id} if user_id else None,
        model_id=model_id,
        model_user_id=user_id,
        stateless=True,
    )
    llm._token_usage_source = source
    llm._request_id = request_id
    return llm, provider


def _settings() -> "Settings":
    """The process settings (imported lazily, as the rest of this module does)."""
    from docsgpt.core.settings import settings

    return settings

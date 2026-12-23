import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

# Re-exported here so existing call sites (and tests) that do
# ``from docsgpt.core.model_settings import ModelRegistry`` keep
# working. The implementation lives in ``docsgpt/core/model_registry.py``.
# Imported lazily inside ``__getattr__`` to avoid an import cycle with
# ``model_yaml`` → ``model_settings`` (this file).


class ModelProvider(str, Enum):
    OPENAI = "openai"
    OPENAI_COMPATIBLE = "openai_compatible"
    OPENROUTER = "openrouter"
    ANTHROPIC = "anthropic"
    GROQ = "groq"
    GOOGLE = "google"
    DOCSGPT = "docsgpt"
    NOVITA = "novita"
    # Not an LLM provider: the catalog of OCR models (``kind: ocr``), which
    # are priced like any model and never dispatched through ``LLMCreator``.
    OCR = "ocr"


#: What a registered model does: answer chats, or read scanned pages. An
#: ``ocr`` model is a price record for the OCR engine; nothing lists it for
#: people to pick, and a chat request that names one is refused.
MODEL_KINDS = ("chat", "ocr")


@dataclass
class ModelCapabilities:
    supports_tools: bool = False
    # On unless a catalog or BYOM entry turns it off.
    supports_structured_output: bool = True
    supports_streaming: bool = True
    supported_attachment_types: List[str] = field(default_factory=list)
    context_window: int = 128000
    # Most tokens one call may generate, reasoning included where the provider
    # counts it. Sent in each provider's own parameter; a lower per-request
    # limit wins. None leaves the provider's default.
    max_output_tokens: Optional[int] = None
    # USD per 1M tokens; consumed by ``docsgpt/pricing.py``. ``None`` means
    # "not declared": the call is recorded at $0 unless
    # ``QUOTA_UNPRICED_RATE_PER_MILLION`` is set.
    input_cost_per_million: Optional[float] = None
    output_cost_per_million: Optional[float] = None
    # Rates for the prompt-cache sub-bins of the prompt total. ``None`` bills
    # those tokens at ``input_cost_per_million``.
    cached_input_cost_per_million: Optional[float] = None
    cache_write_cost_per_million: Optional[float] = None
    # OCR models only: USD per page, for engines billed by the page. Engines
    # billed by the token use the two per-million rates above. ``None`` means
    # "not declared" (see ``docsgpt.pricing.resolve_ocr_rates``).
    cost_per_page: Optional[float] = None
    # OpenAI reasoning-model effort hint (none/minimal/low/medium/high/xhigh;
    # the accepted subset is model-dependent). Consumed by OpenAILLM — sent
    # top-level on Chat Completions and nested under ``reasoning`` on the
    # Responses path; ignored by providers that don't accept it.
    first_token_timeout: Optional[float] = None
    stall_timeout: Optional[float] = None
    answer_timeout: Optional[float] = None
    reasoning_effort: Optional[str] = None
    # Which OpenAI wire protocol the model speaks: "chat_completions"
    # (the default) or "responses" (the /v1/responses endpoint). Set per
    # model so only models that actually support the Responses API opt in.
    api_flavor: str = "chat_completions"
    # Where images a tool returned go: "native" (inside the tool result),
    # "follow_up" (a user message after the tool results), or None for what
    # the wire API supports (see ``docsgpt.llm.tool_images``).
    tool_result_images: Optional[str] = None
    # Responses API only: mark explicit prompt-cache breakpoints on user
    # messages (``prompt_cache_breakpoint``). GPT-5.6 and later cache only at
    # breakpoints, so a turn that resends its history unchained reads the
    # cache back only through them; earlier models reject the field with a 400.
    prompt_cache_breakpoints: bool = False
    # Responses API only: false sends this model's requests unchained even
    # when OPENAI_RESPONSES_STORE is on (``store`` false, no
    # ``previous_response_id``, the full input with encrypted reasoning items
    # every time), for models that do not reuse the prompt cache across
    # chained requests. True follows the setting; it cannot turn store on.
    responses_store: bool = True
    # Chat Completions only: send a stored thought back as ``reasoning_content``
    # on its assistant message. DeepSeek thinking mode requires it on a
    # tool-call turn and most endpoints ignore it, but some (Mistral) refuse
    # the request with a 422, so they set this to false.
    send_reasoning_content: bool = True


@dataclass
class AvailableModel:
    id: str
    provider: ModelProvider
    display_name: str
    description: str = ""
    capabilities: ModelCapabilities = field(default_factory=ModelCapabilities)
    enabled: bool = True
    # Left out of listings and automatic picks, but runs for whatever names
    # it: a saved agent or workflow, a request, an operator setting.
    hidden: bool = False
    base_url: Optional[str] = None
    # User-facing label distinct from dispatch provider (e.g. mistral
    # routed through openai_compatible).
    display_provider: Optional[str] = None
    # Sent in the API call's ``model`` field; falls back to ``self.id``
    # for built-ins where id IS the upstream name.
    upstream_model_id: Optional[str] = None
    # "builtin" for catalog YAMLs, "user" for a person's BYOM records,
    # "team" for a team's (owned by its principal).
    source: str = "builtin"
    # One of ``MODEL_KINDS``. The registry keeps ``ocr`` models apart from the
    # chat catalog, so every listing and lookup of models to chat with holds
    # ``chat`` ones only.
    kind: str = "chat"
    # Decrypted/resolved at registry-merge time. Never serialized.
    api_key: Optional[str] = field(default=None, repr=False, compare=False)

    # True only for a compatible server deliberately configured without a key.
    keyless: bool = False

    @property
    def hosted_docsgpt(self) -> bool:
        """Whether this model sends requests to hosted DocsGPT, regardless of its display label."""
        from docsgpt.llm.credential_scope import hosted_docsgpt_endpoint

        return self.provider == ModelProvider.DOCSGPT or hosted_docsgpt_endpoint(self.base_url)

    def to_dict(self) -> Dict:
        result = {
            "id": self.id,
            "provider": self.display_provider or self.provider.value,
            "display_name": self.display_name,
            "description": self.description,
            "supported_attachment_types": self.capabilities.supported_attachment_types,
            "supports_tools": self.capabilities.supports_tools,
            "supports_structured_output": self.capabilities.supports_structured_output,
            "supports_streaming": self.capabilities.supports_streaming,
            "context_window": self.capabilities.context_window,
            "api_flavor": self.capabilities.api_flavor,
            "reasoning_effort": self.capabilities.reasoning_effort,
            "enabled": self.enabled,
            "source": self.source,
        }
        if self.hosted_docsgpt:
            result["hosted_docsgpt"] = True
        if self.base_url:
            result["base_url"] = self.base_url
        return result


def __getattr__(name):
    """Lazy re-export of ``ModelRegistry`` from ``model_registry.py``.

    Done lazily to avoid an import cycle: ``model_registry`` imports
    ``model_yaml`` which imports the dataclasses from this file.
    """
    if name == "ModelRegistry":
        from docsgpt.core.model_registry import ModelRegistry as _MR

        return _MR
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

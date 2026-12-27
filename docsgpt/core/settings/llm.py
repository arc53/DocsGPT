"""LLM providers, API keys and per-provider tunables."""

from __future__ import annotations

from typing import Optional

from pydantic import Field

from docsgpt.core.settings._shared import SettingsGroup


class LLMSettings(SettingsGroup):
    """Which model answers, how it is reached, and provider-specific behaviour."""

    LLM_PROVIDER: str = Field(
        default="docsgpt",
        description=(
            "Default provider when LLM_NAME is unset: docsgpt, openai, anthropic, "
            "google, groq, openrouter, novita or openai_compatible. For your own OpenAI-compatible server use "
            "openai with OPENAI_BASE_URL."
        ),
    )
    ENABLE_HOSTED_DOCSGPT: bool = Field(
        default=False,
        description=(
            "Also offer the hosted DocsGPT model when using another provider or OPENAI_BASE_URL. "
            "Selecting it sends prompts, chat history and retrieved text to https://oai.arc53.com. "
            "The stock LLM_PROVIDER=docsgpt setup already uses this service."
        ),
    )
    LLM_NAME: Optional[str] = Field(
        default=None,
        description=(
            "Default model id. For a cloud provider it must be an id from docsgpt/core/models/*.yaml or a "
            "MODELS_CONFIG_DIR YAML, e.g. gpt-5.5. An unavailable id leaves the default unset. Required for "
            "multiple openai_compatible endpoints. With OPENAI_BASE_URL, list the server's model ids, "
            "comma-separated, default first."
        ),
    )
    LLM_FIRST_TOKEN_TIMEOUT: float = Field(
        default=300, gt=0,
        description="Seconds allowed for a stream's first chunk, overridden by the model YAML first_token_timeout.",
    )
    LLM_STREAM_STALL_TIMEOUT: float = Field(
        default=120, gt=0,
        description=(
            "Maximum gap between stream chunks after the first, overridden by the model YAML stall_timeout. "
            "After a reasoning chunk the longer of this and the first-token timeout applies."
        ),
    )
    LLM_ANSWER_TIMEOUT: float = Field(
        default=600, ge=0,
        description=(
            "Seconds from the start of a stream for the answer to begin; a model still only reasoning then "
            "hands off to the fallback model, or the turn fails. Overridden by the model YAML answer_timeout. "
            "Raised to the model's first-token timeout when that is longer. 0 turns it off."
        ),
    )
    API_KEY: Optional[str] = Field(default=None, description="LLM API key used by LLM_PROVIDER.")

    # Provider-specific API keys (for multi-model support).
    OPENAI_API_KEY: Optional[str] = Field(default=None, description="OpenAI API key.")
    ANTHROPIC_API_KEY: Optional[str] = Field(default=None, description="Anthropic API key.")
    GOOGLE_API_KEY: Optional[str] = Field(default=None, description="Google AI API key.")
    GROQ_API_KEY: Optional[str] = Field(default=None, description="Groq API key.")
    OPEN_ROUTER_API_KEY: Optional[str] = Field(default=None, description="OpenRouter API key.")
    NOVITA_API_KEY: Optional[str] = Field(default=None, description="Novita API key.")

    OPENAI_API_BASE: Optional[str] = Field(default=None, description="Azure OpenAI API base URL.")
    OPENAI_API_VERSION: Optional[str] = Field(default=None, description="Azure OpenAI API version.")
    AZURE_DEPLOYMENT_NAME: Optional[str] = Field(default=None, description="Azure deployment name for answering.")
    AZURE_EMBEDDINGS_DEPLOYMENT_NAME: Optional[str] = Field(
        default=None, description="Azure deployment name for embeddings."
    )
    OPENAI_BASE_URL: Optional[str] = Field(
        default=None, description="Base URL for OpenAI-compatible model servers."
    )

    LLM_ALLOW_PLAINTEXT_ENDPOINTS: bool = Field(
        default=False,
        description=(
            "Allow a configured LLM API key to be sent over plain http to any endpoint already in that key's "
            "configured scope. Off, plain http is accepted "
            "only for loopback, private and link-local addresses, single-label hosts (Docker service names), "
            "host.docker.internal and names ending in .local, .svc, .internal or .localhost; every other endpoint needs https."
        ),
    )

    FALLBACK_LLM_PROVIDER: Optional[str] = Field(default=None, description="Provider for the fallback LLM.")
    FALLBACK_LLM_NAME: Optional[str] = Field(default=None, description="Model name for the fallback LLM.")
    FALLBACK_LLM_API_KEY: Optional[str] = Field(
        default=None,
        description=(
            "API key for the fallback LLM. Unset uses the fallback provider's own key (e.g. ANTHROPIC_API_KEY), "
            "or API_KEY when FALLBACK_LLM_PROVIDER is LLM_PROVIDER; the primary provider's key never goes to "
            "another provider."
        ),
    )
    TITLE_MODEL_ID: Optional[str] = Field(
        default=None, description="Optional cheaper model for conversation titles; unset reuses the answer model."
    )
    TASK_MODEL_ID: Optional[str] = Field(
        default=None,
        description=(
            "Built-in model for DocsGPT's own jobs (drafting forms, GraphRAG extraction, monitor judging) when "
            "neither the user (Settings > General) nor an admin (Admin > Defaults) picked one; unset uses the "
            "default model. Chats use the agent's model."
        ),
    )
    MODELS_CONFIG_DIR: Optional[str] = Field(
        default=None,
        description=(
            "Directory of operator-supplied model YAMLs, loaded after the built-in catalog; later wins on "
            "duplicate model id. See docsgpt/core/models/README.md."
        ),
    )
    DEFAULT_LLM_TOKEN_LIMIT: int = Field(
        default=128000, description="Context window assumed when the model is not found in the registry."
    )
    RESERVED_TOKENS: dict[str, int] = Field(
        default={"system_prompt": 500, "current_query": 500, "safety_buffer": 1000},
        description="Tokens held back from the context window for the system prompt, the query and a safety buffer.",
    )
    CACHE_REDIS_URL: str = Field(
        default="redis://localhost:6379/2",
        description=(
            "Redis URL for the LLM cache, the live event and notification streams, SSO state and token denylist, "
            "device pairing, MCP OAuth, the API session store, live speech-to-text and the version check."
        ),
    )
    LLM_CACHE_ENABLED: bool = Field(
        default=True,
        description=(
            "Cache LLM answers in Redis (CACHE_REDIS_URL) and replay them for an identical request: same model, "
            "messages and generation parameters. Calls that pass tools are never cached. False turns it off."
        ),
    )
    LLM_CACHE_TTL: int = Field(
        default=1800, gt=0, description="Seconds a cached LLM answer is kept in Redis before it expires."
    )

    # OpenAI Responses API.
    OPENAI_RESPONSES_STORE: bool = Field(
        default=False,
        description=(
            "True persists Responses API calls server-side so previous_response_id can chain turns. False keeps "
            "them stateless, carrying reasoning across the tool loop as encrypted items."
        ),
    )
    OPENAI_RESPONSES_CHAIN_ACROSS_TURNS: bool = Field(
        default=True,
        description=(
            "Cross-turn previous_response_id chaining (store mode only). The chained transcript lives on the "
            "provider and is invisible to every local guard, so it is bounded: a turn starts from the local "
            "history when the previous turn's reported prompt already reached the budget (default: the model's "
            "context window) or when the conversation was compressed after that turn was produced."
        ),
    )
    OPENAI_RESPONSES_CHAIN_BUDGET_TOKENS: Optional[int] = Field(
        default=None, description="Prompt-token budget for cross-turn chaining; unset uses the model's context window."
    )
    OPENAI_RESPONSES_TRUNCATION_AUTO: bool = Field(
        default=False,
        description=(
            'Send truncation: "auto" so the provider drops the oldest input items instead of failing every '
            "request once a chain exceeds the model's window."
        ),
    )
    OPENAI_PROMPT_CACHE_KEY: bool = Field(
        default=True,
        description=(
            "Route a user's Responses API calls to the same prompt-cache shard with an opaque per-user key."
        ),
    )
    OPENAI_PROMPT_CACHE_RETENTION: Optional[str] = Field(
        default=None, description="Request extended prompt-cache retention where the provider offers it."
    )
    OPENAI_REASONING_SUMMARY: str = Field(
        default="auto", description="Reasoning summary mode requested from the Responses API."
    )

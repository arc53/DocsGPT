"""USD cost of LLM calls and OCR requests, from the per-model rates in the model catalogs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from docsgpt.core.settings import settings

#: Decimal places a USD amount is stored to: ``token_usage.cost`` and ``quota_policies.cost_limit_usd``.
#: A page of OCR or a call to a cheap model costs a few thousandths of a cent.
COST_DECIMALS = 8


def format_usd(amount: float) -> str:
    """Return ``amount`` as dollars for a message, e.g. ``$1.25``.

    An amount under a cent is written to ``COST_DECIMALS`` places, without
    trailing zeros, so a tiny limit or spend is not shown as ``$0.00``.

    Args:
        amount: USD, zero or more.

    Returns:
        The amount with a leading ``$`` and at least two decimals.
    """
    decimals = COST_DECIMALS if 0 < amount < 0.01 else 2
    whole, _, fraction = f"{amount:.{decimals}f}".partition(".")
    return f"${whole}.{fraction.rstrip('0').ljust(2, '0')}"


@dataclass(frozen=True)
class ModelRates:
    """USD-per-1M rates for one model; ``None`` cache rates bill at the prompt rate."""

    prompt: float
    generated: float
    cached_input: Optional[float] = None
    cache_write: Optional[float] = None


def _unpriced_rates() -> Optional[ModelRates]:
    """Return the operator's fallback rates for undeclared models, if configured."""
    fallback = settings.QUOTA_UNPRICED_RATE_PER_MILLION
    if not fallback:
        return None
    return ModelRates(prompt=float(fallback[0]), generated=float(fallback[1]))


def resolve_model_rates(model: Optional[str]) -> Optional[ModelRates]:
    """Return the rates for a registry model id.

    Args:
        model: Canonical registry id (catalog id, or the UUID of a BYOM record).

    Returns:
        The declared rates, the ``QUOTA_UNPRICED_RATE_PER_MILLION`` fallback when the
        model declares none, or ``None`` when there is no fallback either.
    """
    # Imported lazily: the registry pulls in the provider plugins, whose LLM
    # classes import ``docsgpt.usage`` and, through it, this module.
    from docsgpt.core.model_registry import ModelRegistry

    if not model:
        return _unpriced_rates()
    registry = ModelRegistry.get_instance()
    entry = registry.models.get(str(model))
    if entry is None and model == settings.FALLBACK_LLM_NAME:
        entry = registry.get_global_fallback_model(settings)
    if entry is None:
        return _unpriced_rates()
    caps = entry.capabilities
    if caps.input_cost_per_million is None or caps.output_cost_per_million is None:
        return _unpriced_rates()
    cached = caps.cached_input_cost_per_million
    written = caps.cache_write_cost_per_million
    return ModelRates(
        prompt=float(caps.input_cost_per_million),
        generated=float(caps.output_cost_per_million),
        cached_input=float(cached) if cached is not None else None,
        cache_write=float(written) if written is not None else None,
    )


@dataclass(frozen=True)
class OcrRates:
    """What an OCR model charges: by the page, by the token, or both; ``None`` is "no such rate".

    Attributes:
        per_page: USD per page.
        prompt: USD per 1M prompt tokens.
        generated: USD per 1M generated tokens.
        from_fallback: The rates are ``QUOTA_UNPRICED_RATE_PER_MILLION``, for
            a model nobody priced, not rates anyone declared for it.
    """

    per_page: Optional[float] = None
    prompt: Optional[float] = None
    generated: Optional[float] = None
    from_fallback: bool = False

    @property
    def free(self) -> bool:
        """Whether the model is declared free: every rate it has is 0, and it has one.

        Never for the fallback rates, whatever they are: a fallback of 0
        records unpriced models at cost 0, it does not say their endpoints
        bill nothing.
        """
        if self.from_fallback:
            return False
        rates = [rate for rate in (self.per_page, self.prompt, self.generated) if rate is not None]
        return bool(rates) and not any(rates)


def ocr_rates_declared(capabilities: Any) -> Optional[OcrRates]:
    """The rates an OCR model's catalog entry declares, or ``None`` when it declares none.

    Each rate stands on its own: an entry with only an output-token rate is
    priced by it. Dropping a rate declared alone would leave a model with a
    price looking free, or priced by the fallback for models nobody priced.

    Args:
        capabilities: The entry's ``ModelCapabilities``.
    """
    per_page = capabilities.cost_per_page
    prompt = capabilities.input_cost_per_million
    generated = capabilities.output_cost_per_million
    if per_page is None and prompt is None and generated is None:
        return None
    return OcrRates(
        per_page=float(per_page) if per_page is not None else None,
        prompt=float(prompt) if prompt is not None else None,
        generated=float(generated) if generated is not None else None,
    )


def resolve_ocr_rates(model: Optional[str], config: Optional[Any] = None) -> Optional[OcrRates]:
    """Return the rates of an OCR model (``kind: ocr``) by its registry id.

    These rates are also what makes OCR free or not
    (``docsgpt.core.ocr_models.ocr_is_free``): rates that are all 0 are free,
    and no rates at all (``None``) are not.

    Args:
        model: The OCR model's registry id (``docsgpt.core.ocr_models.configured_ocr_model_id``).
        config: The settings that say which OCR engine is live; the process settings when left out.

    Returns:
        The rates its entry declares, each on its own: ``cost_per_page``,
        the prompt-token rate, the generated-token rate. One rate is enough
        to price the model. For an id with no entry, or an entry with no
        rate: zero rates when it is the model of an OCR engine on the
        operator's own hardware that ``OCR_MODEL`` puts no price on
        (``own_hardware_model_id``), else the
        ``QUOTA_UNPRICED_RATE_PER_MILLION`` fallback as per-token rates
        (marked ``from_fallback``, so never free), or ``None`` when there is
        no fallback either.
    """
    from docsgpt.core.model_registry import ModelRegistry
    from docsgpt.core.ocr_models import own_hardware_model_id

    ocr_models = getattr(ModelRegistry.get_instance(), "ocr_models", None) or {}
    entry = ocr_models.get(str(model)) if model else None
    if entry is not None:
        declared = ocr_rates_declared(entry.capabilities)
        if declared is not None:
            return declared
    if model and str(model) == own_hardware_model_id(config):
        # A local Ollama or vLLM nobody priced: recorded, never charged, whatever the fallback.
        return OcrRates(per_page=0.0, prompt=0.0, generated=0.0)
    fallback = _unpriced_rates()
    if fallback is None:
        return None
    return OcrRates(prompt=fallback.prompt, generated=fallback.generated, from_fallback=True)


def compute_ocr_cost_usd(
    model: Optional[str],
    *,
    pages: int = 0,
    prompt_tokens: int = 0,
    generated_tokens: int = 0,
) -> float:
    """Return the USD cost of one OCR request to ``model``; ``0.0`` when it has no rates.

    Args:
        model: The OCR model's registry id.
        pages: Pages the request was billed for.
        prompt_tokens: Prompt tokens the engine reported.
        generated_tokens: Generated tokens the engine reported.

    Returns:
        ``pages`` at the per-page rate plus the tokens at the per-token
        rates, each only where the model declares that rate.
    """
    rates = resolve_ocr_rates(model)
    if rates is None:
        return 0.0
    cost = max(int(pages or 0), 0) * rates.per_page if rates.per_page is not None else 0.0
    if rates.prompt is not None:
        cost += max(int(prompt_tokens or 0), 0) * rates.prompt / 1_000_000.0
    if rates.generated is not None:
        cost += max(int(generated_tokens or 0), 0) * rates.generated / 1_000_000.0
    return cost


def is_priced(model: Optional[str]) -> bool:
    """Return whether calls to ``model``, a chat or an OCR model, are recorded with a cost."""
    return resolve_model_rates(model) is not None or resolve_ocr_rates(model) is not None


def cost_from_rates(
    rates: ModelRates,
    prompt_tokens: int,
    generated_tokens: int,
    cached_tokens: Optional[int] = 0,
    cache_write_tokens: Optional[int] = 0,
) -> float:
    """Return the USD cost of one call at ``rates``.

    ``prompt_tokens`` is the provider's billing total; ``cached_tokens`` and
    ``cache_write_tokens`` are the parts of it read from or written to the prompt
    cache. The sub-bins are clamped to the prompt total, so a malformed report can
    never price a call below "everything cached".
    """
    prompt_total = max(int(prompt_tokens or 0), 0)
    cached = min(max(int(cached_tokens or 0), 0), prompt_total)
    written = min(max(int(cache_write_tokens or 0), 0), prompt_total - cached)
    regular = prompt_total - cached - written
    cached_rate = rates.cached_input if rates.cached_input is not None else rates.prompt
    write_rate = rates.cache_write if rates.cache_write is not None else rates.prompt
    return (
        regular * rates.prompt
        + cached * cached_rate
        + written * write_rate
        + max(int(generated_tokens or 0), 0) * rates.generated
    ) / 1_000_000.0


def compute_cost_usd(
    model: Optional[str],
    prompt_tokens: int,
    generated_tokens: int,
    cached_tokens: Optional[int] = 0,
    cache_write_tokens: Optional[int] = 0,
) -> float:
    """Return the USD cost of one call to ``model``; ``0.0`` when it has no rates."""
    rates = resolve_model_rates(model)
    if rates is None:
        return 0.0
    return cost_from_rates(rates, prompt_tokens, generated_tokens, cached_tokens, cache_write_tokens)

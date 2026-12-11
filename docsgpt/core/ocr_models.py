"""Which model-registry entry prices the deployment's OCR.

Remote OCR engines are billed like models, so each has an entry in the model
catalogs (``kind: ocr``, see ``docsgpt/core/models/ocr.yaml``) carrying its
rates. ``OCR_MODEL`` names the entry outright; unset, it follows from
``OCR_ENGINE`` and that engine's own model setting, so a deployment that
configured OCR before the entries existed is priced without a new setting.
Local engines (tesseract, and docling's ocrmac and rapidocr) have no entry
and cost nothing.
"""

from __future__ import annotations

from typing import Any, Optional

#: Engines that run inside the worker, on the operator's own machine: no
#: request leaves it, so none is billed. Every other engine is a remote one,
#: and a remote engine this module cannot name a model for (a fork's) must be
#: given one with ``OCR_MODEL``.
LOCAL_OCR_ENGINES = frozenset({"tesseract", "auto", "ocrmac", "rapidocr"})


def _process_settings() -> Any:
    from docsgpt.core.settings import settings

    return settings


def _engine(settings: Any) -> str:
    """``OCR_ENGINE`` as the engines spell it."""
    return str(getattr(settings, "OCR_ENGINE", "") or "tesseract").strip().lower()


def deepseek_ocr_model_id(provider: str, model: str) -> str:
    """The registry id of a DeepSeek-OCR model as one provider serves it.

    The provider is part of the id because providers price, and name, the
    same model differently: ``deepseek-ai/DeepSeek-OCR`` is DeepInfra's hosted
    model and also what a local vLLM serves for nothing.

    Args:
        provider: ``OCR_DEEPSEEK_PROVIDER`` (``novita``, ``deepinfra``, ``ollama``, ``vllm``, ``custom``).
        model: The model name sent to that provider's endpoint.
    """
    return f"{provider}/{model}"


def configured_ocr_model_id(config: Optional[Any] = None) -> Optional[str]:
    """The registry id of the OCR model the settings make live.

    Args:
        config: The settings to read; the process settings when left out.

    Returns:
        ``OCR_MODEL`` when set. Otherwise the id ``OCR_ENGINE`` implies:
        ``<provider>/<model>`` for ``deepseek`` (the ``OCR_DEEPSEEK_PROVIDER``
        preset's model, or ``OCR_DEEPSEEK_MODEL``), and ``None`` for a local
        engine, which makes no billed request. The id need not be in the
        catalog: one that is not is recorded at cost 0.
    """
    settings = config if config is not None else _process_settings()
    explicit = str(getattr(settings, "OCR_MODEL", None) or "").strip()
    if explicit:
        return explicit
    if _engine(settings) != "deepseek":
        return None
    from docsgpt.parser.file.ocr_parser import resolve_deepseek_endpoint

    endpoint = resolve_deepseek_endpoint(settings)
    if not endpoint.model:
        return None
    return deepseek_ocr_model_id(endpoint.provider, endpoint.model)


def ocr_runs_on_own_hardware(config: Optional[Any] = None) -> bool:
    """Whether the configured OCR engine is known to run on the operator's own machines.

    True for a local engine (:data:`LOCAL_OCR_ENGINES`) and for DeepSeek-OCR
    on the ``ollama`` and ``vllm`` presets. A hosted preset, a ``custom``
    endpoint, which may be anyone's, and any engine this build does not know
    answer False: their requests need a rate to have a cost.

    Args:
        config: The settings to read; the process settings when left out.
    """
    settings = config if config is not None else _process_settings()
    engine = _engine(settings)
    if engine in LOCAL_OCR_ENGINES:
        return True
    if engine != "deepseek":
        return False
    from docsgpt.parser.file.ocr_parser import resolve_deepseek_endpoint

    endpoint = resolve_deepseek_endpoint(settings)
    return not endpoint.hosted and endpoint.provider != "custom"


def own_hardware_model_id(config: Optional[Any] = None) -> Optional[str]:
    """The id of the model ``OCR_ENGINE`` implies on the operator's own hardware, while ``OCR_MODEL`` is unset.

    That is DeepSeek-OCR on a local Ollama or vLLM. Left without a rate in
    the catalogs it is priced at zero (``pricing.resolve_ocr_rates``): the
    fallback rate for unpriced models is for endpoints that may bill, and
    must never charge a user for the operator's own GPU. An entry under this
    id, or one named with ``OCR_MODEL``, prices own hardware as it says.

    Args:
        config: The settings to read; the process settings when left out.

    Returns:
        The id, or ``None`` for a hosted, custom or unknown engine, a local
        engine (which has no model) and any setup that sets ``OCR_MODEL``.
    """
    settings = config if config is not None else _process_settings()
    if str(getattr(settings, "OCR_MODEL", None) or "").strip() or not ocr_runs_on_own_hardware(settings):
        return None
    return configured_ocr_model_id(settings)


def ocr_is_free(config: Optional[Any] = None) -> bool:
    """Whether the configured OCR costs nobody anything.

    The one meaning of "free", for what is charged, what counts toward a
    token quota and what is refused. It is read from the rates:

    * an engine that runs inside the worker (:data:`LOCAL_OCR_ENGINES`) sends
      no request, so it is free; or
    * every rate of the live OCR model is 0 (``pricing.resolve_ocr_rates`` of
      :func:`configured_ocr_model_id`). That is own hardware nobody priced
      (:func:`own_hardware_model_id`), and any entry, hosted or not, whose
      rates are declared as 0.

    A model with a rate above 0 is not free, wherever it runs, and neither is
    one with no rate at all (a hosted or custom endpoint nobody priced, an
    ``OCR_MODEL`` no catalog holds): it is recorded at cost 0 for want of a
    rate, or at ``QUOTA_UNPRICED_RATE_PER_MILLION``, which say nothing of
    what it costs. That fallback set to 0 makes nothing free.

    Free OCR is never refused for want of a payer or of a balance, and its
    usage rows carry no tokens (``ocr_usage``).

    Args:
        config: The settings to read; the process settings when left out.
            The rates are those of the process's model catalogs either way.
    """
    settings = config if config is not None else _process_settings()
    if _engine(settings) in LOCAL_OCR_ENGINES:
        return True
    from docsgpt.pricing import resolve_ocr_rates

    rates = resolve_ocr_rates(configured_ocr_model_id(settings), settings)
    return rates is not None and rates.free


def free_ocr_model_id(config: Optional[Any] = None) -> Optional[str]:
    """The id of the live OCR model when its requests are free (:func:`ocr_is_free`), else ``None``.

    Its requests are recorded, with their pages, at cost 0 and with no tokens
    (``ocr_usage.record_ocr_request``). A local engine is free and has no
    model: it sends no request to record.

    Args:
        config: The settings to read; the process settings when left out.
    """
    settings = config if config is not None else _process_settings()
    return configured_ocr_model_id(settings) if ocr_is_free(settings) else None

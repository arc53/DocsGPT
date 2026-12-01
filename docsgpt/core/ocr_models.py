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


def ocr_is_free(config: Optional[Any] = None) -> bool:
    """Whether the configured OCR costs nobody anything.

    A local engine, or DeepSeek-OCR on the operator's own hardware, with no
    price put on it (``OCR_MODEL`` unset). Free OCR is never refused for want
    of a payer or of a balance. Naming an entry in ``OCR_MODEL`` puts a price
    on the operator's own GPU, and that OCR is then held to both.

    Args:
        config: The settings to read; the process settings when left out.
    """
    settings = config if config is not None else _process_settings()
    if str(getattr(settings, "OCR_MODEL", None) or "").strip():
        return False
    return ocr_runs_on_own_hardware(settings)


def free_ocr_model_id(config: Optional[Any] = None) -> Optional[str]:
    """The id of the live OCR model when its requests cost nothing, else ``None``.

    That is the model ``OCR_ENGINE`` implies (``OCR_MODEL`` unset) on the
    operator's own hardware: DeepSeek-OCR on a local Ollama or vLLM. Its
    requests are recorded, with their pages, at cost 0 and with no tokens
    (``ocr_usage.record_ocr_request``): the fallback rate for unpriced models
    is for endpoints that may bill, and must never charge a user, in dollars
    or against a token quota, for the operator's own GPU. Naming an entry
    with ``OCR_MODEL`` prices own hardware as that entry says.

    Args:
        config: The settings to read; the process settings when left out.
    """
    settings = config if config is not None else _process_settings()
    if str(getattr(settings, "OCR_MODEL", None) or "").strip() or not ocr_runs_on_own_hardware(settings):
        return None
    return configured_ocr_model_id(settings)

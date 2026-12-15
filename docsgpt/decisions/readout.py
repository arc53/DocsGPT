"""How DocsGPT reads answers from the model, the same way in every backend.

The vendored release client computes the answers. This module holds what DocsGPT adds on top, so the ONNX and
torch engines, the vLLM calibration and the answers a ``decide`` server sends all agree:

- **Calibration by family.** ``tag:billing`` is calibrated as the model has it: its own entry, else its family's
  ``tag:*`` (the per-item entries from v0.3 on, which the release client reads too), else ``tag`` (v0.2 and v0.1
  have only those).
- **One confidence.** A choice's ``confidence`` is its calibrated top probability, the number ``min_confidence`` and
  every other choice threshold compare. The release client and ``arcd serve`` report TypeSafe System One's rescaled
  ``(top - 1/K) / (1 - 1/K)`` instead; DocsGPT never passes that on. A score's ``confidence`` stays the release
  client's: how concentrated the levels are.
- **``fits``** on a choice the model reads one option per pass: each option's own probability of fitting, so "none
  fits" is every value under ``FIT_THRESHOLD``. Models that read a choice in one pass give none.

It also renders a state as the release client does and says whether any of it was left out (``state_text``), and
lists the passes a question needs (``suffixes``).
"""

from __future__ import annotations

from typing import Any, Optional

from docsgpt.decisions.questions import family
from docsgpt.decisions.vendor.arc_decide import ANSWER_CUE, branch_texts, fit_state, suffix_text, to_text
from docsgpt.decisions.vendor.arc_decide import Decider as ReleaseDecider

#: An option fits when its ``fits`` value is at least this; none fits when every option is below it.
FIT_THRESHOLD = 0.5


def calibration_key(key: str, temperature: dict) -> str:
    """The key a question is calibrated under: ``key`` when the model has an entry for it or for its family's
    ``<family>:*``, else its family (``tag`` for ``tag:billing``)."""
    by_question = temperature.get("by_question", {})
    if ":" not in key or key in by_question or f"{family(key)}:*" in by_question:
        return key
    return family(key)


def answer(question: dict, kind: str, probabilities: list[float],
           fits: Optional[dict[str, float]] = None) -> dict:
    """The wire-shaped answer, in the release client's shapes but with a choice's ``confidence`` as its top
    probability, and ``fits`` when given."""
    out = ReleaseDecider._answer(question, kind, probabilities)
    if kind == "choice":
        out["confidence"] = max(probabilities)
        if fits is not None:
            out["fits"] = fits
    return out


def suffixes(serving: dict, question: dict) -> list[str]:
    """The text after the state for each pass a question needs, as the release client's ``Decider.suffixes``:
    one per option for a choice read one option per pass.

    Args:
        serving: The model's ``arcd_serving.json`` (or ``ModelSpec.serving``).
        question: The question.
    """
    if serving.get("choice_readout") == "branch" and question.get("type") == "choice":
        return [f"{text}{ANSWER_CUE}" for text in branch_texts(question, serving.get("branch_stem", "isolated"))]
    return [suffix_text(question)]


def state_text(tokenizer: Any, state: Any, max_state_tokens: int, fit: bool) -> tuple[str, bool]:
    """The state as the release client's ``state_text`` renders it, and whether any of it was left out.

    Args:
        tokenizer: ``encode``/``decode``, as the release client's.
        state: The state.
        max_state_tokens: The model's limit.
        fit: The model's ``fit_states``: shorten a long ``passage`` or ``source`` first, keeping the rest.

    Raises:
        TypeError, ValueError: When the state does not render or the tokenizer refuses it.
    """
    fitted = fit_state(tokenizer, state, max_state_tokens) if fit else state
    text = to_text(fitted)
    ids = tokenizer.encode(text, add_special_tokens=False)
    if len(ids) <= max_state_tokens:
        return text, fitted is not state
    return tokenizer.decode(ids[:max_state_tokens]) + " ...[truncated]", True


class Readout:
    """Mixed into a release ``Decider`` (or an object with its ``meta``): ``read`` is DocsGPT's answer to one
    question from the label logits at the end of each of its passes.

    A class that mixes it in also sets ``_answer = staticmethod(readout.answer)``, so the release client's
    ``_read`` shapes its answers as ``answer`` does.
    """

    meta: dict

    def read(self, key: str, question: dict, rows: list) -> dict:
        """The answer from each pass's label logits (``rows``, in ``suffixes`` order), calibrated under
        ``calibration_key``."""
        return self._read(calibration_key(key, self.meta.get("temperature", {})), question, rows)

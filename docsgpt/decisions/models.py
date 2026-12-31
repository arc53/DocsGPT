"""The registered decision models, their pinned constants and which one a runtime uses.

Identity needs no download: ``model_version()`` comes from these constants, so a feature can look up scores it
stored earlier without loading anything. The constants are checked against each repository's ``arcd_serving.json``
in the tests; on load, the files' own hashes win (see ``backends.onnx``). The heads, the calibration map and the
readout switches are here too, because the vLLM protocol applies them on this side of the wire and downloads only
the tokenizer.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class ModelSpec:
    """One published decision model.

    Attributes:
        id: Hugging Face repository.
        revision: The pinned commit.
        layers: Decoder layers (informational).
        prompt_hash: The release client's ``PROMPT_HASH`` the model was trained with.
        calibration: First 12 hex of the sha256 of the heads and temperatures in ``arcd_serving.json``.
        max_state_tokens: Tokens of state kept; the rest is cut.
        onnx_dtype: Weight type of the ``onnx/`` export, for the runtime label.
        min_free_mb: Memory a load needs free, the ``DECISION_MIN_FREE_MB`` default.
        serving: What ``arcd_serving.json`` says about reading the model (``SERVING_KEYS``): its ``heads``, its
            ``temperature`` map (without the ``fit_sets`` notes), and, from v0.3 on, ``choice_readout``,
            ``branch_stem`` and ``fit_states``.
    """

    id: str
    revision: str
    layers: int
    prompt_hash: str
    calibration: str
    max_state_tokens: int
    onnx_dtype: str
    min_free_mb: int
    serving: dict = field(default_factory=dict, compare=False, repr=False)

    @property
    def branched(self) -> bool:
        """Whether a choice is read one option per pass from the ``option`` head, which also gives each option's
        own probability of fitting (``fits``) and takes any number of options."""
        return self.serving.get("choice_readout") == "branch"

    @property
    def fit_states(self) -> bool:
        """Whether the model shortens an over-long ``passage`` or ``source`` itself, keeping the rest of the state,
        so callers send the whole text."""
        return bool(self.serving.get("fit_states"))


#: The parts of ``arcd_serving.json`` a client reads the model with, kept in ``ModelSpec.serving``.
SERVING_KEYS = ("heads", "temperature", "choice_readout", "branch_stem", "fit_states")

#: Label tokens of each head of v0.2 and v0.1; both read the same ones.
_LABELS = {
    "noul": [9834, 902],
    "score:4": [15, 16, 17, 18],
    "score:3": [20, 21, 22],
    "choice": [362, 425, 356, 422, 468, 434, 479, 472, 358, 619, 730, 444, 386, 451, 506, 393],
}


def _heads(noul: float, score4: list[float], score3: list[float]) -> dict:
    return {
        "noul": {"tokens": _LABELS["noul"], "bias": noul},
        "score:4": {"tokens": _LABELS["score:4"], "bias": score4},
        "score:3": {"tokens": _LABELS["score:3"], "bias": score3},
        "choice": {"tokens": _LABELS["choice"], "bias": [0.0] * len(_LABELS["choice"])},
    }


V03 = ModelSpec(
    id="arc53/arc-decide-0.4b-v0.3",
    revision="c804955b550f67aee3384da243342ec2f9972683",
    layers=16,
    prompt_hash="78cfb276f93a",
    calibration="c7216a906f52",
    max_state_tokens=2048,
    onnx_dtype="int8",
    min_free_mb=1200,  # peaks at 963 MiB over every call shape
    serving={
        "heads": {
            "noul": {"tokens": [9834, 902], "bias": 0.016881698742508888},
            "score:5": {"tokens": [], "bias": [
                -0.003014399902895093, -0.015078086405992508, 0.00553746847435832, -0.014291097410023212,
                -0.013022301718592644,
            ]},
            "score:4": {"tokens": [15, 16, 17, 18], "bias": [
                -0.008916212245821953, -0.00385504518635571, -0.00011540726700332016, -0.0074994005262851715,
            ]},
            "score:3": {"tokens": [20, 21, 22],
                        "bias": [0.005579916760325432, -0.006692289374768734, -0.009220541454851627]},
            "option": {"tokens": [23, 902], "bias": -0.025333227589726448},
        },
        "temperature": {
            "noul": 1.0797751623277103, "score": 1.0144684800791504, "choice": 1.4125375446227555,
            "by_question": {
                "frustrated": 0.3548133892335756, "asks_human": 0.7079457843841382, "relevant": 1.0694,
                "injection": 1.0919, "answer": 2.417315480804105, "tag": 0.9623506263980889,
                "supported": 1.0000000000000004, "needs_retrieval": 1.3373, "needs_clarification": 1.3037,
                "goal_met": 0.5843414133735179, "missed_tool": 0.9015, "needs_tool": 1.0434,
                "placeholders": 1.0000000000000004, "cites_sources": 1.1659144011798324,
                "tool_needed": 1.1220184543019638, "right_tool": 1.0797751623277103,
                "tool_succeeded": 1.0000000000000004, "result_used": 0.8912509381337459,
                "induced_by_untrusted": 1.0391223038351698, "needs_code": 1.7113283041617817,
                "needs_math": 1.6468978654828692, "long_output": 1.8478497974222916, "creative": 1.6468978654828692,
                "policy": 1.1404, "standalone": 0.9064, "sources_lack": 1.1659144011798324,
                "memory_worthy": 1.1220184543019638, "sentiment": 0.5843414133735179, "grade": 1.1127,
                "severity": 1.1346, "reasoning_effort": 1.0797751623277103, "model_tier": 1.2115276586285892,
                "complexity": 1.0000000000000004, "action_risk": 1.3081774742601948, "reaction": 0.825404185268019,
                "answer_status": 0.7943282347242819, "unanswered_reason": 0.7644222742526006,
                "request_type": 0.6812920690579616, "goal_status": 1.1206, "route": 1.0104,
                "intent": 1.4125375446227555, "topic": 1.0797751623277103, "branch": 1.0884, "request_kind": 1.067,
                "reply_act": 1.0833, "answer_outcome": 1.0649, "gap_reason": 1.0973, "doc_task": 1.0797751623277103,
                "deliverable": 0.9623506263980889, "question_type": 1.0521, "task_type": 1.0718,
                "revision_reason": 1.0391223038351698, "classify": 1.0797751623277103, "load_group:*": 1.0556,
                "load_tool:*": 1.0246, "tag:*": 1.0468,
            },
            "choice_sigmoid": 0.8912509381337459,
            "choice_buckets": {
                "answer_outcome": {"5-8": 1.0649},
                "branch": {"5-8": 1.0943, "2": 1.0219, "9-16": 1.0971, "3-4": 1.0689},
                "gap_reason": {"5-8": 1.0973}, "goal_status": {"5-8": 1.1206}, "question_type": {"5-8": 1.0521},
                "reply_act": {"9-16": 1.0833}, "request_kind": {"5-8": 1.067},
                "route": {"5-8": 1.0337, "9-16": 0.9817}, "task_type": {"5-8": 1.0718},
            },
            "choice_catchall": {
                "branch": -0.0801, "gap_reason": -0.0147, "question_type": 0.0327, "reply_act": 0.0184,
                "request_kind": -0.0051, "route": 0.008, "task_type": 0.0223,
            },
        },
        "choice_readout": "branch",
        "branch_stem": "isolated",
        "fit_states": True,
    },
)
V02 = ModelSpec(
    id="arc53/arc-decide-0.4b-v0.2",
    revision="cb32fe9190a78aed4291fd8e8f087628dc5053df",
    layers=16,
    prompt_hash="78cfb276f93a",
    calibration="c3bc72ff6907",
    max_state_tokens=2048,
    onnx_dtype="int8",
    min_free_mb=1200,  # peaks at 978 MiB over every call shape
    serving={
        "heads": _heads(
            0.0012515024282038212,
            [0.0031790027860552073, -0.005675514228641987, 0.0009620477794669569, 0.0025524271186441183],
            [0.00550613459199667, 0.0031515166629105806, -0.014491165988147259],
        ),
        "temperature": {
            "noul": 1.0000000000000004, "score": 0.9958365752606795, "choice": 1.4125375446227555,
            "by_question": {
                "frustrated": 0.3831186849557289, "asks_human": 0.7356422544596417, "injection": 1.0000000000000004,
                "relevant": 0.926118728128794, "goal_met": 0.5843414133735179, "answer": 1.995262314968881,
                "supported": 0.9623506263980889, "tag": 0.926118728128794, "needs_retrieval": 1.0391223038351698,
                "needs_clarification": 0.9623506263980889, "tool_needed": 1.0391223038351698,
                "right_tool": 0.9623506263980889, "tool_succeeded": 1.0391223038351698,
                "result_used": 0.926118728128794, "induced_by_untrusted": 1.0391223038351698,
                "sentiment": 0.6072021956909888, "severity": 1.0000000000000004, "grade": 1.0000000000000004,
                "complexity": 0.9623506263980889, "reaction": 0.7644222742526006,
                "answer_status": 0.7644222742526006, "unanswered_reason": 0.7079457843841382,
                "request_type": 0.6556418494179792, "intent": 1.4125375446227555, "topic": 0.9623506263980889,
            },
        },
    },
)
V01 = ModelSpec(
    id="arc53/arc-decide-0.6b-v0.1",
    revision="a03cd6bc45fa7b75e05489454e2084bd3516db17",
    layers=28,
    prompt_hash="78cfb276f93a",
    calibration="680b3c70a92c",
    max_state_tokens=2048,
    onnx_dtype="fp32",
    min_free_mb=3200,  # ~2.9 GB on an analytics turn
    serving={
        "heads": _heads(
            0.0023702443577349186,
            [0.0011492845369502902, -0.003303258214145899, 0.0005224453052505851, 0.0006493947003036737],
            [0.0025686242152005434, 0.002364307176321745, -0.00862978771328926],
        ),
        "temperature": {
            "noul": 1.0391223038351698, "score": 1.023003591673832, "choice": 1.4125375446227555,
            "by_question": {
                "relevant": 1.0000000000000004, "injection": 1.2115276586285892, "supported": 0.926118728128794,
                "goal_met": 0.5623413251903493, "tag": 1.0000000000000004, "frustrated": 0.3831186849557289,
                "asks_human": 0.7356422544596417, "needs_retrieval": 1.0797751623277103,
                "needs_clarification": 1.0000000000000004, "answer": 1.995262314968881,
                "tool_needed": 1.1220184543019638, "right_tool": 0.9623506263980889,
                "tool_succeeded": 1.0000000000000004, "result_used": 0.7644222742526006,
                "induced_by_untrusted": 1.0391223038351698, "grade": 1.0000000000000004,
                "severity": 1.0797751623277103, "complexity": 1.0391223038351698, "sentiment": 0.6072021956909888,
                "answer_status": 0.7644222742526006, "unanswered_reason": 0.7356422544596417,
                "request_type": 0.6556418494179792, "intent": 1.4125375446227555, "topic": 1.0391223038351698,
                "reaction": 0.7943282347242819,
            },
        },
    },
)

REGISTRY: dict[str, ModelSpec] = {spec.id: spec for spec in (V03, V02, V01)}

#: The model each runtime uses when ``DECISION_MODEL`` is unset. ``torch`` is ``docsgpt decide-server`` on a GPU;
#: ``remote`` is a ``decide`` server that does not report its model (``arcd serve``); one that does is taken at its
#: word.
DEFAULT_FOR_RUNTIME = {"onnx": V03.id, "torch": V03.id, "vllm": V03.id, "remote": V03.id}


def lookup(model_id: str) -> Optional[ModelSpec]:
    """The registered model with this id (Hub ids are case-insensitive), or ``None``."""
    wanted = model_id.strip().lower()
    return next((spec for spec in REGISTRY.values() if spec.id.lower() == wanted), None)


def select(runtime: str = "onnx") -> Optional[ModelSpec]:
    """The model for a runtime: ``DECISION_MODEL`` when set, else the runtime's default.

    Returns:
        The spec, or ``None`` when ``DECISION_MODEL`` names an unregistered model.
    """
    from docsgpt.core.settings import settings

    return lookup(settings.DECISION_MODEL or DEFAULT_FOR_RUNTIME[runtime])


def calibration_hash(serving: dict) -> str:
    """The calibration identity of an ``arcd_serving.json``: its heads and temperatures, hashed."""
    payload = {"heads": serving["heads"], "temperature": serving["temperature"]}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:12]


def version(spec: ModelSpec, calibration: Optional[str] = None) -> str:
    """``<repo>/p<prompt_hash>/c<calibration>``, the key under which answers may be stored.

    The Hub commit and the runtime are left out: client-only commits happen, and the int8 and fp16 runs of a model
    agree within its parity tier, so neither should invalidate stored scores.
    """
    return f"{spec.id}/p{spec.prompt_hash}/c{calibration or spec.calibration}"

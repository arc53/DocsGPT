"""The ``vllm`` protocol: stock vLLM serving a decision model, read one label token at a time.

The published safetensors fold the decision heads into the rows of a few vocabulary tokens, so stock vLLM can
serve the model unchanged with ``--logprobs-mode processed_logprobs --max-logprobs 16``. Each pass of a (state,
question) is one ``POST /v1/completions``: the prompt as token ids, built here exactly as the release client builds
it (state fitted or cut to ``max_state_tokens``, prefix and suffix encoded apart), ``max_tokens`` 1, sampling
restricted to the head's label tokens, and their log-probabilities returned. A question is one pass, except a choice
the model reads one option per pass (v0.3's ``option`` head), which is one per option. After that restriction the
labels' log-probabilities share one normaliser, so they are the head's logits up to a constant, which every
readout cancels (a softmax over a head's labels, or the difference of the ``option`` head's two); the bias and
calibration the folded rows cannot carry are applied here, with the release client's code and the model's vendored
constants (``models.ModelSpec.serving``). vLLM's prefix cache shares each state's prompt between its passes.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from docsgpt.decisions import readout
from docsgpt.decisions.backends import Outcome
from docsgpt.decisions.backends.http import RemoteBackend
from docsgpt.decisions.models import ModelSpec, lookup
from docsgpt.decisions.types import Lane, Request
from docsgpt.decisions.vendor.arc_decide import Decider as ReleaseDecider

logger = logging.getLogger(__name__)

#: ``priority`` per lane when ``DECISION_VLLM_PRIORITY`` is on; vLLM serves lower values first.
PRIORITY = {"hot": 0, "background": 10}


class Calibration(readout.Readout, ReleaseDecider):
    """One model's heads and calibration, applied with the release client's own code, without the model.

    ``labels`` gives the label tokens a question's passes are read at, and ``read`` (``readout.Readout``) the answer
    from each pass's scores, keyed by token id. It never calls the release client's ``__init__``, which downloads
    and loads the model: only its reading code is used, over ``spec.serving``.
    """

    _answer = staticmethod(readout.answer)

    def __init__(self, spec: ModelSpec):
        """Read the heads, the calibration and the readout from ``spec.serving``."""
        self.meta = spec.serving
        self.column = {t: t for head in spec.serving["heads"].values() for t in head["tokens"]}

    def labels(self, key: str, question: dict) -> list[int]:
        """The label tokens each pass of a question is read at."""
        return self._head(key, question)[1]


class VllmBackend(RemoteBackend):
    """Decisions from stock vLLM; the prompt, truncation and calibration are computed on this side."""

    runtime_key = "vllm"
    needs_tokenizer = True
    per_question = True

    def __init__(self, transport: Any = None, **kwargs: Any):
        super().__init__(transport, **kwargs)
        self.runtime = "vllm"
        self._served = self.spec.id  # the name vLLM serves the model under, from the probe
        self._calibration = Calibration(self.spec)

    def _run(self, requests: list[Request], lane: Lane, start: float, deadline: float) -> list[Outcome | str]:
        from docsgpt.core.settings import settings

        budget = max(0.0, deadline - start)
        out: list[Outcome | str] = ["bad_item"] * len(requests)  # kept only by a state that does not render
        encoded: dict[int, tuple[list[int], list[list[list[int]]], bool]] = {}
        jobs = []
        submitted = self._clock()
        for i, request in enumerate(requests):
            try:
                prefix, groups, truncated = self.encode(request)
            except (TypeError, ValueError):  # the state does not render
                continue
            encoded[i] = prefix, groups, truncated
            for (key, question), group in zip(request.questions.items(), groups):
                labels = self._calibration.labels(key, question)
                for j, suffix in enumerate(group):
                    body = {
                        "model": self._served, "prompt": prefix + suffix, "max_tokens": 1, "temperature": 1.0,
                        "logprobs": len(labels), "allowed_token_ids": labels, "return_tokens_as_token_ids": True,
                    }
                    if settings.DECISION_VLLM_PRIORITY:
                        body["priority"] = PRIORITY[lane]
                    jobs.append((lambda body=body, labels=labels: self._complete(body, labels, lane, deadline,
                                                                                 budget), (i, key, j)))
        results: dict[int, dict[str, dict[int, Any]]] = {i: {} for i in encoded}
        for (i, key, j), result in self._gather(jobs, lane, deadline):
            results[i].setdefault(key, {})[j] = result
        for i, by_key in results.items():
            prefix, groups, truncated = encoded[i]
            tokens = len(prefix) + sum(len(s) for group in groups for s in group)
            out[i] = self._outcome(requests[i], by_key, truncated, tokens, submitted)
        return out

    def _complete(self, body: dict, labels: list[int], lane: Lane, deadline: float,
                  budget: float) -> tuple[dict[int, float], float, float] | str:
        """One completion: the labels' log-probabilities by token id, with its start and end, or the reason it has
        none.

        A refusal (an HTTP 4xx) says nothing of whether the item was at fault, and a reply that leaves label tokens
        out is a server not configured for the model: both are ``backend_error``, as in ``RemoteBackend``.
        """
        began = self._clock()
        reply = self._send("POST", "/v1/completions", body, lane=lane, deadline=deadline, budget=budget,
                           check=lambda data: isinstance(data["choices"][0]["logprobs"]["top_logprobs"][0], dict))
        if reply.data is None:
            return "backend_error" if reply.reason == "rejected" else reply.reason
        top = reply.data["choices"][0]["logprobs"]["top_logprobs"][0]
        by_id = {}
        for token, logprob in top.items():
            name, _, number = str(token).partition("token_id:")
            if not name and number.isdigit() and isinstance(logprob, (int, float)):
                by_id[int(number)] = float(logprob)
        if any(t not in by_id for t in labels):
            self._log_once("labels", logging.WARNING, "vLLM left label tokens out of its reply: serve the decision "
                           "model with --logprobs-mode processed_logprobs and --max-logprobs 16")
            return "backend_error"
        return {t: by_id[t] for t in labels}, began, self._clock()

    def _outcome(self, request: Request, by_key: dict[str, dict[int, Any]], truncated: bool, input_tokens: int,
                 submitted: float) -> Outcome | str:
        """The state's answers once every pass has its log-probabilities; else the first reason one failed."""
        for key in request.questions:
            for result in by_key[key].values():
                if isinstance(result, str):
                    return result
        answers = {}
        for key, q in request.questions.items():
            passes = by_key[key]
            answers[key] = self._calibration.read(key, q, [passes[j][0] for j in sorted(passes)])
        done = [r for passes in by_key.values() for r in passes.values()]
        first, last = min(r[1] for r in done), max(r[2] for r in done)
        return Outcome(answers, (last - first) * 1000, (first - submitted) * 1000, truncated, input_tokens)

    # Identity

    def _models_shape(self, data: Any) -> bool:
        entries = data["data"]
        return isinstance(entries, list) and bool(entries) and all(isinstance(e, dict) for e in entries)

    def _identify(self, data: Any) -> Optional[str]:
        """Find the decision model among the served ones, by its name or the repository it was loaded from.

        A single model served under a name of its own is taken as this one, logged once: vLLM reports no prompt
        or calibration to check. Another registered model is refused.
        """
        entries = data["data"]
        names = [(str(e.get("id", "")), str(e.get("root", ""))) for e in entries]
        match = next((e for e, pair in zip(entries, names) if any(lookup(n) is self.spec for n in pair)), None)
        if match is None and len(entries) == 1 and not any(lookup(n) for n in names[0]):
            match = entries[0]
            self._log_once("identity", logging.INFO, "vLLM serves %s; its answers are taken as %s's",
                           match.get("id"), self.spec.id)
        if match is None:
            self._log_once("wrong_model", logging.WARNING, "vLLM does not serve %s (it serves %s); decisions fail "
                           "open", self.spec.id, ", ".join(str(e.get("id")) for e in entries))
            return "wrong_model"
        self._said.discard("wrong_model")
        self._served = str(match.get("id"))
        return None

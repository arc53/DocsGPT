import logging
from abc import ABC, abstractmethod
from typing import Any, Callable, ClassVar, Collection, Dict, Iterable, Iterator, List, NamedTuple, Optional, Tuple

import anthropic
import httpx2
import openai

from docsgpt.cache import gen_cache, stream_cache

from docsgpt.core.settings import settings
from docsgpt.core.run_budget import check_round, is_budget_exhausted
from docsgpt.core.transport_errors import RETRYABLE_TRANSPORT_ERRORS
from docsgpt.llm.deadlines import (
    StreamLengthNoAnswerError,
    StreamNoAnswerError,
    StreamStalledError,
    carries_answer,
    is_call_started,
    is_thought,
    timed_stream,
)
from docsgpt.error import bounded_error_text, provider_failure_text
from docsgpt.quotas.payer import current_run_billing
from docsgpt.usage import gen_token_usage, stream_token_usage

logger = logging.getLogger(__name__)


class ProviderStreamError(RuntimeError):
    """A provider reported a failed stream, even though the transport stayed connected."""


class StreamDeadlines(NamedTuple):
    """A model's stream limits in seconds; ``answer`` is None when time-to-answer is unlimited."""

    first_token: float
    stall: float
    answer: Optional[float]


# Errors safe to retry the primary once on: the request either never
# reached the server (connect), or the peer closed the connection before
# a proper end-of-stream marker (read/protocol). None of these leave a
# side effect on the upstream, so a repeat call is cheap and idempotent.
# Excludes API-level errors (4xx / 5xx status) which are not transport
# retries — RateLimitError needs backoff, BadRequestError won't get any
# better on retry, and the existing fallback handles both.
# Both HTTP stacks are listed because the providers are split across them and
# the two libraries' exception classes are unrelated types: openai, anthropic,
# google-genai and the MCP client run on httpx2, while elevenlabs,
# qdrant-client and daytona are still on httpx. Naming only one silently stops
# matching for half the providers — the retry just never fires.
STREAM_TRANSPORT_ERRORS = RETRYABLE_TRANSPORT_ERRORS + (openai.APIConnectionError,)

# After output, SDK error frames and stream stalls also interrupt a reply.
# This broader set must not enable same-primary transport retries.
STREAM_INTERRUPTION_ERRORS = STREAM_TRANSPORT_ERRORS + (
    StreamStalledError, ProviderStreamError, openai.APIError, anthropic.APIError,
)

# Private gen kwarg: the output tokens a caller wants room for, mapped to
# ``max_tokens`` through the model that answers, the fallback included
# (``_with_output_limit``). ``_execute_with_fallback`` pops it before any
# provider call, and the usage decorators drop it too, so it never reaches
# a provider SDK that forwards kwargs verbatim.
OUTPUT_TOKENS_WANTED = "_output_tokens_wanted"


def _check_run_limits() -> None:
    """Refuse the next model call of the run in progress when one of its limits is used up.

    Raises:
        RunLimitReached: From the run's ``RunLimits.check_call``.
    """
    billing = current_run_billing()
    if billing is not None and billing.limits is not None:
        billing.limits.check_call()


def fallback_reason(error: BaseException) -> str:
    """A short, content-free name for why a model call was handed to a fallback.

    The error's class, and its HTTP status when it carries one
    (``InternalServerError/500``). Never the message: it can quote the
    request or the provider's internals.

    Args:
        error: What the primary raised.

    Returns:
        The reason.
    """
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    name = type(error).__name__
    return f"{name}/{status}" if isinstance(status, int) else name


def _after_primary_reasoning(stream: Iterable[Any]) -> Iterator[Any]:
    """Pass a fallback's stream through, starting its reasoning on a new paragraph.

    The primary's reasoning already reached the user; without the break the
    two run together in one block of text.
    """
    separated = False
    for chunk in stream:
        if not separated and is_thought(chunk):
            separated = True
            chunk = {**chunk, "thought": "\n\n" + str(chunk.get("thought") or "")}
        yield chunk


def optional_int(value) -> Optional[int]:
    """Coerce a provider-reported count to int, keeping "unreported" as None.

    Cache bins persist as NULL when a provider says nothing and as 0 when it
    reports zero, so the two must stay distinguishable all the way from the
    usage object: providers report ``cached_tokens: 0`` on every uncached
    request, and folding that into "unknown" would file the ordinary case as
    no-data.

    Args:
        value: The raw attribute off a provider usage object.

    Returns:
        The integer value, or None when absent or not a number.
    """
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _with_output_limit(llm: Any, kwargs: Dict, wanted: Optional[int]) -> Dict:
    """``kwargs`` with the ``max_tokens`` that ``llm`` should get for ``wanted`` output tokens.

    The limit is asked of the model that will answer (``output_token_limit``),
    since providers differ: one that applies a default limit gets ``wanted``
    lowered to its cap, one that sends none gets none, whatever the primary got.

    Args:
        llm: The LLM about to be called, primary or fallback.
        kwargs: The call's kwargs.
        wanted: The output tokens the caller wants room for, or None when it named none.

    Returns:
        ``kwargs`` itself when ``wanted`` is None, else a copy whose ``max_tokens`` is the
        model's limit, or absent when the model sends none.
    """
    if wanted is None:
        return kwargs
    mapped = {key: value for key, value in kwargs.items() if key != "max_tokens"}
    limit = llm.output_token_limit(wanted)
    if limit is not None:
        mapped["max_tokens"] = limit
    return mapped


def responder(llm: Any) -> Any:
    """The instance that gave ``llm``'s latest answer: the fallback, when it did.

    ``BaseLLM.answered_by``'s last entry is the latest call's.
    """
    answered = getattr(llm, "answered_by", None)
    last = answered[-1] if isinstance(answered, list) and answered else None
    if isinstance(last, dict) and last.get("fallback"):
        return getattr(llm, "_fallback_llm", None)
    return llm


def cut_off(llm: Any) -> bool:
    """Whether ``llm``'s last answer stopped at its output limit, read from the instance that answered."""
    return getattr(responder(llm), "_last_finish_reason", None) == "length"


def _clear_finish(llm: Any) -> None:
    """Forget the finish signal of ``llm``'s previous streamed call before the next one starts.

    Args:
        llm: The LLM about to stream.
    """
    llm._stream_reached_finish = False
    llm._last_finish_reason = None


class BaseLLM(ABC):
    # Stamped onto the ``llm_stream_start`` event so dashboards can group
    # calls by vendor. Subclasses override.
    provider_name: ClassVar[str] = "unknown"

    # Name of the gen kwarg this provider takes structured output on
    # ("response_format" for OpenAI-wire classes, "response_schema" for
    # Google, "output_format" for Anthropic); None = the provider has no
    # structured-output kwarg.
    structured_output_kwarg: ClassVar[Optional[str]] = None

    # The output-token limit the provider sends on a call that names none;
    # None = it sends none, so the model's own maximum applies (see
    # ``output_token_limit``).
    default_max_tokens: ClassVar[Optional[int]] = None

    # One-shot callers (graph extraction, titles, compression) reuse an
    # instance across unrelated calls: a stateless one never chains them on
    # the provider nor keeps them there (``LLMCreator.create_llm(stateless=)``).
    stateless: bool = False

    # Names of the offered tools whose calls are told of when the model begins
    # them. An adapter that yields a call only once it is whole yields
    # ``call_started`` for these first.
    _announced_tools: Collection[str] = ()

    # (json_schema, strict) last passed to ``prepare_structured_output_format``;
    # lets a cross-provider fallback re-prepare the schema in the backup's own
    # format instead of forwarding a kwarg the backup cannot read.
    _structured_output_source: Optional[Tuple[Dict, bool]] = None

    # Gen kwargs that carry structured output, across providers. Kept here
    # (not on the provider subclasses) because the adapter has to recognize
    # every provider's kwarg, not just its own.
    _STRUCTURED_OUTPUT_KWARGS: ClassVar[Tuple[str, ...]] = (
        "response_format",
        "response_schema",
        "output_format",
    )

    def __init__(
        self,
        decoded_token=None,
        agent_id=None,
        model_id=None,
        base_url=None,
        backup_models=None,
        model_user_id=None,
        capabilities=None,
    ):
        self.decoded_token = decoded_token
        self.agent_id = str(agent_id) if agent_id else None
        self.model_id = model_id
        self.base_url = base_url
        self.token_usage = {"prompt_tokens": 0, "generated_tokens": 0}
        self._backup_models = backup_models or []
        self._fallback_llm = None
        # Registry-resolved per-model capability overrides (BYOM caps,
        # operator YAML). None falls back to provider-class defaults.
        self.capabilities = capabilities
        # BYOM-resolution scope captured at LLM creation time so backup
        # / fallback lookups hit the same per-user layer as the primary.
        self.model_user_id = model_user_id
        # Provider whose model actually produced the most recent response.
        # Equals ``provider_name`` until a cross-provider fallback swaps the
        # responding model mid-call (see ``_stream_with_fallback``); the
        # handler layer reads this to parse chunks with the right provider's
        # handler instead of the primary's.
        self._responding_provider = self.provider_name
        # Files-API id of each ``file`` part this instance built from an
        # attachment, mapped to that attachment's id, so a fallback swaps
        # each part for its own file's text.
        self._file_part_attachments: Dict[str, str] = {}
        # The models that answered this instance's calls, one entry per
        # change (see ``_note_answer``), in order.
        self.answered_by: List[Dict[str, Any]] = []

    @property
    def fallback_llm(self):
        """Lazy-loaded fallback LLM: tries per-agent backup models first,
        then the global FALLBACK_* settings."""
        if self._fallback_llm is not None:
            return self._fallback_llm

        from docsgpt.llm.llm_creator import LLMCreator
        from docsgpt.core.model_utils import (
            get_provider_from_model_id,
            get_api_key_for_provider,
        )

        # model_user_id (BYOM scope) takes precedence over the caller's
        # sub so shared-agent backups resolve under the owner's layer.
        caller_sub = (
            self.decoded_token.get("sub")
            if isinstance(self.decoded_token, dict)
            else None
        )
        backup_user_id = self.model_user_id or caller_sub
        for backup_model_id in self._backup_models:
            try:
                provider = get_provider_from_model_id(
                    backup_model_id, user_id=backup_user_id
                )
                if not provider:
                    logger.warning(
                        f"Could not resolve provider for backup model: {backup_model_id}"
                    )
                    continue
                api_key = get_api_key_for_provider(provider)
                self._fallback_llm = LLMCreator.create_llm(
                    provider,
                    api_key=api_key,
                    user_api_key=getattr(self, "user_api_key", None),
                    decoded_token=self.decoded_token,
                    model_id=backup_model_id,
                    agent_id=self.agent_id,
                    model_user_id=self.model_user_id,
                    stateless=self.stateless,
                )
                # Tag the fallback LLM so its rows land as
                # ``source='fallback'`` in cost-attribution dashboards.
                # Propagate the parent's ``_request_id`` so a user
                # request that ran fallback is still grouped under one id.
                self._fallback_llm._token_usage_source = "fallback"
                self._fallback_llm._request_id = getattr(
                    self, "_request_id", None,
                )
                logger.info(
                    f"Fallback LLM initialized from agent backup model: "
                    f"{provider}/{backup_model_id}"
                )
                return self._fallback_llm
            except Exception as e:
                if is_budget_exhausted(e):
                    raise
                logger.warning(
                    f"Failed to initialize backup model {backup_model_id}: {str(e)}"
                )
                continue

        # Fall back to global FALLBACK_* settings. Forward
        # ``model_user_id`` here too: deployments can configure
        # ``FALLBACK_LLM_NAME`` to a BYOM UUID, and that UUID is owned
        # by the same user the primary model was resolved under.
        if settings.FALLBACK_LLM_PROVIDER and settings.FALLBACK_LLM_NAME:
            try:
                # Unset FALLBACK_LLM_API_KEY means the fallback provider's own
                # key (API_KEY only when it is LLM_PROVIDER), never the
                # primary provider's.
                self._fallback_llm = LLMCreator.create_llm(
                    settings.FALLBACK_LLM_PROVIDER,
                    api_key=settings.FALLBACK_LLM_API_KEY
                    or get_api_key_for_provider(settings.FALLBACK_LLM_PROVIDER),
                    user_api_key=getattr(self, "user_api_key", None),
                    decoded_token=self.decoded_token,
                    model_id=settings.FALLBACK_LLM_NAME,
                    global_fallback=True,
                    agent_id=self.agent_id,
                    model_user_id=self.model_user_id,
                    stateless=self.stateless,
                )
                # Same rationale as the agent-backup branch.
                self._fallback_llm._token_usage_source = "fallback"
                self._fallback_llm._request_id = getattr(
                    self, "_request_id", None,
                )
                logger.info(
                    f"Fallback LLM initialized from global settings: "
                    f"{settings.FALLBACK_LLM_PROVIDER}/{settings.FALLBACK_LLM_NAME}"
                )
            except Exception as e:
                if is_budget_exhausted(e):
                    raise
                logger.error(
                    f"Failed to initialize fallback LLM: {str(e)}", exc_info=True
                )

        return self._fallback_llm

    def _note_answer(
        self, llm: "BaseLLM", model: Any, *, fallback: bool = False, reason: Optional[str] = None
    ) -> None:
        """Record which model produced a call's output, when that changed.

        Called on the first chunk (or the result) of every call made through
        this instance, the primary's own and a fallback's alike, so a turn
        whose tool rounds were answered by different models lists each
        switch. A call that produced nothing is never recorded.

        Args:
            llm: The instance that answered (this one, or its fallback).
            model: The model id it was called with.
            fallback: The answer came from the fallback model.
            reason: Why the fallback ran (``fallback_reason``).
        """
        entry: Dict[str, Any] = {
            "model": str(model or getattr(llm, "model_id", None) or ""),
            "provider": getattr(llm, "_provider_plugin", None) or llm.provider_name,
            "fallback": bool(fallback),
        }
        if fallback and reason:
            entry["reason"] = reason
        log = getattr(self, "answered_by", None)
        if not isinstance(log, list):
            log = self.answered_by = []
        if log and {k: log[-1].get(k) for k in ("model", "provider", "fallback")} == {
            k: entry[k] for k in ("model", "provider", "fallback")
        }:
            return
        log.append(entry)

    def _noting_answer(self, stream: Iterable[Any], llm: "BaseLLM", model: Any, **flags: Any) -> Iterator[Any]:
        """Pass ``stream`` through, recording its model on the first chunk."""
        first = True
        for chunk in stream:
            if first:
                self._note_answer(llm, model, **flags)
                first = False
            yield chunk

    @staticmethod
    def _remove_null_values(args_dict):
        if not isinstance(args_dict, dict):
            return args_dict
        return {k: v for k, v in args_dict.items() if v is not None}

    @staticmethod
    def _fallback_payload_fits(fallback, kwargs) -> bool:
        """Whether the failed request's payload can fit the fallback model.

        A primary rejected for size (context-length 400, capacity cap) hands
        the *same* oversized payload to the fallback, which then rejects it
        too — one guaranteed-failed provider call plus one estimated-prompt
        ``token_usage`` row for nothing. Skip the attempt when the estimated
        prompt already exceeds the fallback's context window. Estimation
        errors never block the attempt.
        """
        messages = kwargs.get("messages")
        if not messages:
            return True
        try:
            from docsgpt.core.model_utils import get_token_limit
            from docsgpt.usage import _count_prompt_tokens

            estimated = _count_prompt_tokens(messages, tools=kwargs.get("tools"))
            dispatch = kwargs.get("_attachment_dispatch")
            if dispatch is not None:
                # Native parts the token counter cannot see (file ids, images).
                estimated += int(dispatch.usage_tokens(messages) or 0)
            limit = get_token_limit(
                getattr(fallback, "_canonical_model_id", None) or fallback.model_id,
                user_id=getattr(fallback, "model_user_id", None),
            )
            # 10% slack: the tiktoken estimate over-counts vs provider
            # tokenizers (and ``get_token_limit`` returns a conservative
            # default for unregistered models) — only skip when the payload
            # is decisively over, never on a borderline estimate.
            if estimated > int(limit * 1.1):
                logger.warning(
                    f"Skipping fallback to {fallback.model_id}: estimated "
                    f"prompt (~{estimated} tokens) cannot fit its context "
                    f"window ({limit} tokens)."
                )
                return False
        except Exception:
            logger.debug("Fallback payload size estimation failed", exc_info=True)
        return True

    @staticmethod
    def _fallback_attachment_texts(attachments) -> Dict[str, str]:
        """Extracted attachment texts by attachment id, for file-part swaps."""
        texts: Dict[str, str] = {}
        for attachment in attachments or []:
            if not isinstance(attachment, dict):
                continue
            attachment_id = attachment.get("id") or attachment.get("_id")
            if attachment_id and attachment.get("content"):
                texts[str(attachment_id)] = attachment["content"]
        return texts

    def _file_part_text(self, part, file_texts) -> Optional[str]:
        """The extracted text of the attachment a ``file`` part was built from."""
        file_id = (part.get("file") or {}).get("file_id")
        owners = getattr(self, "_file_part_attachments", None) or {}
        attachment_id = owners.get(file_id) if file_id else None
        return file_texts.get(attachment_id) if attachment_id else None

    def _prepare_fallback_messages(self, fallback, messages, attachments=None, dropped=None, keep=None):
        """Rebuild primary-prepared messages so the fallback can accept them.

        ``prepare_messages_with_attachments`` ran against the *primary*
        model, so by the time a fallback engages the array can carry content
        parts the backup provider cannot take: ``file`` parts hold Files-API
        ids only the primary's endpoint+credential can resolve, and
        ``image_url`` parts 4xx on non-vision models. Handing them over
        unchanged makes the fallback die exactly like the primary did
        ("Fallback LLM also failed"). Swap what the fallback can't accept
        for text — the extracted content of the attachment the part was built
        from, matched by attachment id — and collapse all-text parts arrays to
        plain string content, the one shape every chat endpoint accepts.

        Args:
            fallback: The fallback LLM.
            messages: The primary's messages.
            attachments: The turn's attachment rows (their text is swapped in).
            dropped: Collects the names of files whose part had no text to
                stand in for it.
            keep: Messages the fallback's own provider built (a re-planned
                turn); passed through as they are.

        Returns:
            Messages the fallback can accept.
        """
        if not messages:
            return messages
        try:
            supported = list(fallback.get_supported_attachment_types() or [])
        except Exception:
            supported = []
        keeps_images = any(str(t).startswith("image/") for t in supported)
        # A Files-API id resolves only against the endpoint + credential
        # that minted it (the invariant ``_scoped_file_id`` enforces), so a
        # pdf-capable fallback keeps file parts only on the same endpoint.
        keeps_files = "application/pdf" in supported
        if keeps_files:
            try:
                self_scope = getattr(self, "_endpoint_scope", None)
                fallback_scope = getattr(fallback, "_endpoint_scope", None)
                keeps_files = (
                    callable(self_scope)
                    and callable(fallback_scope)
                    and self_scope() == fallback_scope()
                )
            except Exception:
                keeps_files = False
        file_texts = self._fallback_attachment_texts(attachments)
        prepared = []
        kept = [k for k in keep or () if k is not None]
        for message in messages:
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list) or any(message is k for k in kept):
                prepared.append(message)
                continue
            parts = []
            all_text = True
            for part in content:
                part_type = part.get("type") if isinstance(part, dict) else None
                if part_type == "file" and not keeps_files:
                    text = self._file_part_text(part, file_texts)
                    if text:
                        parts.append(
                            {
                                "type": "text",
                                "text": f"File content:\n\n{text}",
                            }
                        )
                    else:
                        filename = (part.get("file") or {}).get(
                            "filename"
                        ) or "attachment"
                        if dropped is not None:
                            dropped.append(filename)
                        parts.append(
                            {
                                "type": "text",
                                "text": f"[File '{filename}' could not be included]",
                            }
                        )
                elif part_type == "image_url" and not keeps_images:
                    parts.append(
                        {
                            "type": "text",
                            "text": "[Image attachment omitted: the responding "
                            "model does not support image input]",
                        }
                    )
                else:
                    parts.append(part)
                    if part_type != "text":
                        all_text = False
            if all_text:
                text = "\n\n".join(
                    p.get("text", "") for p in parts if isinstance(p, dict)
                )
                prepared.append({**message, "content": text})
            else:
                prepared.append({**message, "content": parts})
        return prepared

    def _model_window(self, llm) -> Optional[int]:
        """The context window of ``llm``'s model, or None when unknown.

        Looked up by the registry id: ``model_id`` is the upstream name, and
        the registry knows a BYOM model only by its UUID.
        """
        try:
            from docsgpt.core.model_utils import get_token_limit

            model_id = getattr(llm, "_canonical_model_id", None) or llm.model_id
            return int(get_token_limit(model_id, user_id=getattr(llm, "model_user_id", None)))
        except Exception:
            return None

    def _fallback_request(self, fallback, kwargs: Dict, error: BaseException) -> Optional[Dict]:
        """The kwargs for the fallback call, or None when it must not be tried.

        The fallback is skipped when the primary hit its context window and
        the fallback's window is no larger, when a document would reach it
        with nothing to stand in for it (it would answer without the file the
        user sent), and when the payload it would really receive — the
        turn's attachments re-planned for its window, file parts swapped for
        text — cannot fit that window.

        Args:
            fallback: The fallback LLM.
            kwargs: The primary call's kwargs.
            error: What the primary raised.

        Returns:
            The fallback's kwargs, or None.
        """
        from docsgpt.agents.context_overflow import is_context_length_error

        if is_context_length_error(error):
            primary_window = self._model_window(self)
            fallback_window = self._model_window(fallback)
            if primary_window and fallback_window and fallback_window <= primary_window:
                logger.warning(
                    f"Not falling back to {fallback.model_id}: the request did not fit "
                    f"{self.model_id} ({primary_window} tokens) and the fallback's window "
                    f"({fallback_window} tokens) is no larger."
                )
                return None
        fallback_kwargs = {**kwargs, "model": fallback.model_id}
        fallback_kwargs = self._adapt_structured_output_kwargs(fallback, fallback_kwargs)
        messages = fallback_kwargs.get("messages")
        if messages:
            dispatch = kwargs.get("_attachment_dispatch")
            replanned = None
            if dispatch is not None:
                try:
                    replanned = dispatch.for_fallback(fallback, messages)
                except Exception as exc:
                    logger.warning("Could not re-plan attachments for the fallback: %s", bounded_error_text(exc))
            if replanned is not None:
                messages = replanned.messages
                fallback_kwargs["_attachment_dispatch"] = replanned.dispatch
            dropped: list = []
            fallback_kwargs["messages"] = self._prepare_fallback_messages(
                fallback,
                messages,
                kwargs.get("_usage_attachments") or kwargs.get("attachments"),
                dropped=dropped,
                keep=[getattr(replanned, "built", None)],
            )
            if dropped:
                logger.warning(
                    f"Not falling back to {fallback.model_id}: {len(dropped)} attached "
                    f"file(s) have no text it could read instead."
                )
                return None
        if not self._fallback_payload_fits(fallback, fallback_kwargs):
            return None
        return fallback_kwargs

    @staticmethod
    def _fallback_enforces_structured_output(fallback) -> bool:
        """Whether the fallback's capabilities still allow schema enforcement."""
        supports = getattr(fallback, "_supports_structured_output", None)
        if supports is None:
            return True
        if not callable(supports):
            return bool(supports)
        try:
            return bool(supports())
        except Exception:
            logger.debug(
                "Structured-output capability check failed for %s; assuming supported",
                type(fallback).__name__,
                exc_info=True,
            )
            return True

    @staticmethod
    def _recover_structured_output_source(present: Dict) -> Optional[Tuple[Dict, bool]]:
        """Recover a raw (schema, strict) pair from already-prepared kwargs.

        Callers that hand-build an OpenAI ``response_format`` never went through
        ``prepare_structured_output_format``, so nothing was recorded; the raw
        schema is still readable out of the envelope. A Google
        ``response_schema`` is a lossy, type-mapped conversion — not reversible —
        so it yields nothing.
        """
        response_format = present.get("response_format")
        if not isinstance(response_format, dict):
            return None
        json_schema = response_format.get("json_schema")
        if not isinstance(json_schema, dict):
            return None
        schema = json_schema.get("schema")
        if not isinstance(schema, dict) or not schema:
            return None
        return schema, bool(json_schema.get("strict", True))

    def _adapt_structured_output_kwargs(self, fallback, kwargs: Dict) -> Dict:
        """Re-express the primary's structured-output kwargs for ``fallback``.

        Structured output is provider-specific: OpenAI-wire classes take
        ``response_format``, Google takes ``response_schema``, Anthropic takes
        ``output_format``. Forwarding the
        primary's kwarg verbatim to a different-family backup either loses
        enforcement silently (Google swallows ``response_format`` in
        ``**kwargs``) or raises ``TypeError`` inside the OpenAI SDK
        (``response_schema`` is not a Chat-Completions param), which turns the
        fallback into no fallback at all.

        Args:
            fallback: Backup LLM the request is about to be re-sent to.
            kwargs: The primary's generation kwargs.

        Returns:
            A copy of ``kwargs`` carrying the backup's own structured-output
            kwarg, or neither when the backup cannot enforce a schema.
        """
        adapted = dict(kwargs)
        present = {
            name: adapted.pop(name)
            for name in self._STRUCTURED_OUTPUT_KWARGS
            if name in adapted
        }
        if not present:
            return adapted

        target = getattr(fallback, "structured_output_kwarg", None)
        if not target or not self._fallback_enforces_structured_output(fallback):
            logger.warning(
                f"Fallback {fallback.model_id} cannot enforce structured "
                f"output; continuing unstructured"
            )
            return adapted

        response_format = present.get("response_format")
        if (
            isinstance(response_format, dict)
            and response_format.get("type") == "json_object"
        ):
            # json_object mode is an OpenAI-wire shape with no wired equivalent
            # elsewhere; keep it only within the same family.
            if target == "response_format":
                adapted[target] = response_format
            else:
                logger.warning(
                    f"Fallback {fallback.model_id} has no json_object mode; "
                    f"continuing unstructured"
                )
            return adapted

        if target in present:
            # Same wire family (OpenAI -> openai_compatible, Google -> Google):
            # the prepared value is already in the backup's format.
            adapted[target] = present[target]
            return adapted

        source = self._structured_output_source
        if not source:
            source = self._recover_structured_output_source(present)
        if not source:
            logger.warning(
                f"Fallback {fallback.model_id} needs {target} but the source "
                f"schema is unavailable; continuing unstructured"
            )
            return adapted

        schema, strict = source
        try:
            prepared = fallback.prepare_structured_output_format(schema, strict=strict)
        except Exception:
            logger.warning(
                f"Failed to prepare structured output for fallback "
                f"{fallback.model_id}; continuing unstructured",
                exc_info=True,
            )
            prepared = None
        if prepared:
            adapted[target] = prepared
        else:
            logger.warning(
                f"Fallback {fallback.model_id} cannot enforce structured "
                f"output; continuing unstructured"
            )
        return adapted

    def _execute_with_fallback(
        self, method_name: str, decorators: list, *args, **kwargs
    ):
        """
        Execute method with fallback support.

        A primary model failure can trigger a single attempt on a configured
        fallback before any answer text or tool call is delivered. There is no error
        classification: 5xx/transient failures are obviously recoverable on a
        different model, and for client-side (4xx) errors — including rate
        limits (429) and provider-specific payload rejections — the one extra
        attempt is cheap insurance, since a second provider often accepts what
        the first refused. ``GeneratorExit``/cancellation are ``BaseException``
        subclasses and so bypass this handler (no fallback on client
        disconnect), which is intentional.

        Args:
            method_name: Name of the raw method ('_raw_gen' or '_raw_gen_stream')
            decorators: List of decorators to apply
            *args: Positional arguments
            **kwargs: Keyword arguments. ``OUTPUT_TOKENS_WANTED`` is popped
                here and becomes each model's own ``max_tokens``.
        """
        wanted = kwargs.pop(OUTPUT_TOKENS_WANTED, None)
        kwargs = _with_output_limit(self, kwargs, wanted)

        check_round()
        # The run's limits, before the primary and again before a retry or a
        # fallback: the call that crossed a limit has completed, so the next
        # one is refused.
        _check_run_limits()

        def decorated_method():
            method = getattr(self, method_name)
            for decorator in decorators:
                method = decorator(method)
            return method(self, *args, **kwargs)

        is_stream = "stream" in method_name

        if is_stream:
            return self._stream_with_fallback(
                decorated_method, method_name, decorators, *args, output_tokens_wanted=wanted, **kwargs
            )

        self._responding_provider = self.provider_name
        try:
            result = decorated_method()
            self._note_answer(self, kwargs.get("model"))
            return result
        except Exception as e:
            if is_budget_exhausted(e):
                raise
            if not self.fallback_llm:
                logger.error("Primary LLM failed and no fallback configured: %s", provider_failure_text(e))
                raise
            fallback = self.fallback_llm
            fallback_kwargs = self._fallback_request(fallback, kwargs, e)
            if fallback_kwargs is None:
                raise
            fallback_kwargs = _with_output_limit(fallback, fallback_kwargs, wanted)
            # The primary may have recorded usage before it failed.
            _check_run_limits()
            self._responding_provider = fallback.provider_name
            logger.warning(
                "Primary LLM failed. Falling back to %s. Error: %s", fallback.model_id, provider_failure_text(e)
            )

            # Mirror the streaming path: emit the fallback's own start event so
            # dashboards attribute the response to the backup provider, not the
            # failed primary.
            fallback._emit_gen_start_log(
                fallback.model_id,
                kwargs.get("messages"),
                kwargs.get("tools"),
                bool(
                    kwargs.get("_usage_attachments")
                    or kwargs.get("attachments")
                ),
            )
            # Apply decorators to fallback's raw method directly — calling
            # fallback.gen() would re-enter the orchestrator and recurse via
            # fallback.fallback_llm.
            fallback_method = getattr(fallback, method_name)
            for decorator in decorators:
                fallback_method = decorator(fallback_method)
            try:
                result = fallback_method(fallback, *args, **fallback_kwargs)
            except Exception as e2:
                logger.error(f"Fallback LLM also failed; giving up: {str(e2)}")
                raise
            self._note_answer(fallback, fallback.model_id, fallback=True, reason=fallback_reason(e))
            return result

    def _max_output_tokens(self) -> Optional[int]:
        """The model's ``max_output_tokens`` from its YAML, or None when it sets none."""
        cap = getattr(self.capabilities, "max_output_tokens", None)
        if isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
            return None
        return cap

    def _capped_output_tokens(self, requested: Any) -> Any:
        """The output-token limit to send: ``requested`` lowered to the model's cap, or the cap when unset."""
        cap = self._max_output_tokens()
        if cap is None:
            return requested
        if isinstance(requested, (int, float)) and not isinstance(requested, bool) and 0 < requested < cap:
            return requested
        return cap

    def output_token_limit(self, wanted: int) -> Optional[int]:
        """The ``max_tokens`` to send for an answer that may need ``wanted`` tokens, or None to send none.

        Only a provider that applies a default limit (``default_max_tokens``)
        gets one. Elsewhere no limit is sent today, and naming one can break the
        call: reasoning and thinking models count their thinking against it, a
        value over the model's limit is refused, and a local server refuses a
        prompt plus limit over its context window.

        Args:
            wanted: The output tokens the caller wants room for.

        Returns:
            ``wanted`` lowered to the model's ``max_output_tokens``, or None.
        """
        if self.default_max_tokens is None:
            return None
        return int(self._capped_output_tokens(wanted))

    def _stream_deadlines(self) -> StreamDeadlines:
        """This model's first-token, inter-chunk and time-to-answer deadlines.

        The global time-to-answer default never undercuts the model's own
        first-token allowance; a model's ``answer_timeout`` is used as set.
        """
        caps = self.capabilities
        first_token = getattr(caps, "first_token_timeout", None) or settings.LLM_FIRST_TOKEN_TIMEOUT
        answer = getattr(caps, "answer_timeout", None)
        if not answer:
            answer = max(settings.LLM_ANSWER_TIMEOUT, first_token) if settings.LLM_ANSWER_TIMEOUT else None
        return StreamDeadlines(
            first_token=first_token,
            stall=getattr(caps, "stall_timeout", None) or settings.LLM_STREAM_STALL_TIMEOUT,
            answer=answer,
        )

    def _stream_transport_timeout(self) -> httpx2.Timeout:
        """A socket timeout matching the stream deadlines.

        Bounds a read abandoned on a silent connection, which no provider
        event can stop, and keeps the SDK default (600 s) from cutting a
        model whose first-token deadline is longer. The time-to-answer limit
        is left out: it is enforced by the consumer and a busy reasoning
        stream sends bytes the whole time.
        """
        deadlines = self._stream_deadlines()
        return httpx2.Timeout(max(deadlines.first_token, deadlines.stall), connect=5.0)

    def _timed_stream(self, factory: Callable[[], Iterator[Any]]) -> Iterator[Any]:
        """Apply this model's deadlines to each provider attempt.

        A stream that ends on the output-token limit before any answer text
        or tool call raises ``StreamLengthNoAnswerError``, so it hands off to
        the fallback like a model that never starts its answer in time.
        """
        deadlines = self._stream_deadlines()
        answered = False
        try:
            for chunk in timed_stream(
                factory,
                first_token=deadlines.first_token,
                stall=deadlines.stall,
                answer_deadline=deadlines.answer,
            ):
                answered = answered or carries_answer(chunk)
                yield chunk
        except StreamNoAnswerError:
            logger.warning(
                "llm_stream_no_answer: reason=no_answer model=%s answer_timeout=%gs",
                self.model_id,
                deadlines.answer,
                extra={
                    "reason": "no_answer",
                    "model": self.model_id,
                    "provider": self.provider_name,
                    "answer_timeout": deadlines.answer,
                },
            )
            raise
        if not answered and getattr(self, "_last_finish_reason", None) == "length":
            # The finish signal ended an empty answer, so the error is no trailing-frame failure.
            self._stream_reached_finish = False
            max_output_tokens = self._max_output_tokens()
            logger.warning(
                "llm_stream_no_answer: reason=length_no_answer model=%s max_output_tokens=%s",
                self.model_id,
                max_output_tokens,
                extra={
                    "reason": "length_no_answer",
                    "model": self.model_id,
                    "provider": self.provider_name,
                    "max_output_tokens": max_output_tokens,
                },
            )
            raise StreamLengthNoAnswerError("The output-token limit was reached before the answer started.")

    def _stream_with_fallback(
        self, decorated_method, method_name, decorators, *args, output_tokens_wanted=None, **kwargs
    ):
        """
        Retry a transport failure once before the first chunk. A fallback
        can still answer after reasoning alone, but it starts from scratch.
        Once text or a tool call has reached the caller, propagate the
        failure so the handler can mark the answer as interrupted.

        ``output_tokens_wanted`` is the ``OUTPUT_TOKENS_WANTED`` value
        ``_execute_with_fallback`` popped: the fallback's ``max_tokens`` is
        mapped from it, not copied from the primary's.
        """
        self._responding_provider = self.provider_name
        # A finish signal belongs to the call that received it. Adapters clear
        # the flag only once their own setup has run, so an error before that
        # (building the request) would read the previous call's finish and be
        # taken for a trailing-frame failure: no fallback, and an empty answer
        # kept as complete.
        _clear_finish(self)
        # A cached fallback may have completed a previous invocation.
        if self._fallback_llm is not None:
            _clear_finish(self._fallback_llm)
        chunks_yielded = 0
        # Reasoning alone is not the answer: a fallback after it repeats nothing.
        answer_yielded = reasoned = tool_delta = False
        primary_model = kwargs.get("model")
        try:
            for chunk in self._timed_stream(decorated_method):
                if is_call_started(chunk):
                    # No output yet: the call can still be written again from its start.
                    yield chunk
                    continue
                if not chunks_yielded:
                    self._note_answer(self, primary_model)
                chunks_yielded += 1
                reasoned = reasoned or is_thought(chunk)
                tool_delta = tool_delta or bool(getattr(getattr(chunk, "delta", None), "tool_calls", None))
                answer_yielded = answer_yielded or carries_answer(chunk)
                yield chunk
            return
        except Exception as e:
            if is_budget_exhausted(e):
                raise
            if getattr(self, "_stream_reached_finish", False):
                # The primary already delivered a finish signal — only
                # trailing frames (usage chunk, [DONE]) failed. Restreaming
                # from the fallback would duplicate the entire answer the
                # user already received (and re-run tool calls). Re-raise;
                # the streaming handler treats post-finish failures as
                # non-fatal.
                logger.warning(
                    f"Primary LLM failed after delivering its finish signal; "
                    f"not engaging fallback. Error: {str(e)}"
                )
                raise
            # Same-primary retry once for transport errors before any chunk
            # was yielded. Covers the observed Azure Responses-API pattern
            # where the peer resets the SSE stream within tens of seconds
            # with a RemoteProtocolError, well before a legitimate fallback
            # scenario. Even a reasoning chunk rules out a same-model retry.
            if (
                chunks_yielded == 0
                and isinstance(e, STREAM_TRANSPORT_ERRORS)
            ):
                logger.warning(
                    f"Primary LLM transport error before any output; "
                    f"retrying once. Error: {str(e)}"
                )
                _check_run_limits()
                # Emit a fresh stream-start so dashboards get one start/
                # finish pair per attempt (stream_token_usage fires a
                # finish per decorated_method invocation).
                self._emit_stream_start_log(
                    kwargs.get("model") or getattr(self, "model_id", None),
                    kwargs.get("messages"),
                    kwargs.get("tools"),
                    bool(
                        kwargs.get("_usage_attachments")
                        or kwargs.get("attachments")
                    ),
                )
                try:
                    for chunk in self._timed_stream(decorated_method):
                        if is_call_started(chunk):
                            yield chunk
                            continue
                        if not chunks_yielded:
                            self._note_answer(self, primary_model)
                        chunks_yielded += 1
                        reasoned = reasoned or is_thought(chunk)
                        tool_delta = tool_delta or bool(getattr(getattr(chunk, "delta", None), "tool_calls", None))
                        answer_yielded = answer_yielded or carries_answer(chunk)
                        yield chunk
                    return
                except Exception as retry_e:
                    if is_budget_exhausted(retry_e):
                        raise
                    # Retry delivered a full stream but died on a trailing
                    # frame (usage chunk, [DONE]) — same guard the outer
                    # except uses. Without this, the fallback would run
                    # and the user would receive the whole answer twice
                    # (and any tool calls would be executed twice).
                    if getattr(self, "_stream_reached_finish", False):
                        logger.warning(
                            f"Primary LLM retry delivered its finish "
                            f"signal, then failed on a trailing frame; "
                            f"not engaging fallback. Error: {str(retry_e)}"
                        )
                        raise
                    logger.warning("Primary LLM retry also failed: %s", provider_failure_text(retry_e))
                    e = retry_e
            if answer_yielded:
                # A tool delta stops fallback, but the handler may still be
                # buffering it. Preserve the exception type for other callers.
                if tool_delta and isinstance(e, STREAM_INTERRUPTION_ERRORS):
                    e.buffered_tool_input = True
                logger.warning(
                    "Primary LLM failed after delivering output, skipping fallback: %s", provider_failure_text(e)
                )
                raise e
            if not self.fallback_llm:
                logger.error("Primary LLM failed and no fallback configured: %s", provider_failure_text(e))
                raise
            fallback = self.fallback_llm
            fallback_kwargs = self._fallback_request(fallback, kwargs, e)
            if fallback_kwargs is None:
                raise
            fallback_kwargs = _with_output_limit(fallback, fallback_kwargs, output_tokens_wanted)
            # The primary may have recorded usage before it failed.
            _check_run_limits()
            self._responding_provider = fallback.provider_name
            fallback._announced_tools = self._announced_tools
            logger.warning(
                "Primary LLM failed mid-stream. Falling back to %s. Error: %s",
                fallback.model_id, provider_failure_text(e),
            )
            # Apply decorators to fallback's raw stream method directly —
            # calling fallback.gen_stream() would re-enter the orchestrator
            # and recurse via fallback.fallback_llm. Emit the stream-start
            # event manually so dashboards still see the fallback's
            # provider/model when the response actually comes from it.
            fallback._emit_stream_start_log(
                fallback.model_id,
                kwargs.get("messages"),
                kwargs.get("tools"),
                bool(
                    kwargs.get("_usage_attachments")
                    or kwargs.get("attachments")
                ),
            )
            fallback_method = getattr(fallback, method_name)
            for decorator in decorators:
                fallback_method = decorator(fallback_method)
            _clear_finish(fallback)
            fallback_stream = fallback._timed_stream(lambda: fallback_method(fallback, *args, **fallback_kwargs))
            if reasoned:
                fallback_stream = _after_primary_reasoning(fallback_stream)
            try:
                yield from self._noting_answer(
                    fallback_stream,
                    fallback,
                    fallback.model_id,
                    fallback=True,
                    reason=fallback_reason(e),
                )
            except Exception as e2:
                logger.error(
                    f"Fallback LLM also failed mid-stream; giving up: {str(e2)}"
                )
                raise

    def gen(self, model, messages, stream=False, tools=None, *args, **kwargs):
        # Mirror gen_stream: emit the start event before the decorators run so
        # ``_usage_attachments`` is still in kwargs (the gen decorators pop it).
        has_attachments = bool(
            kwargs.get("_usage_attachments") or kwargs.get("attachments")
        )
        self._emit_gen_start_log(model, messages, tools, has_attachments)
        decorators = [gen_token_usage, gen_cache]
        return self._execute_with_fallback(
            "_raw_gen",
            decorators,
            model=model,
            messages=messages,
            stream=stream,
            tools=tools,
            *args,
            **kwargs,
        )

    def _emit_gen_start_log(self, model, messages, tools, has_attachments):
        # Non-streaming counterpart to ``_emit_stream_start_log``. Emitted by
        # ``gen()`` before the call — and again for the fallback provider in
        # ``_execute_with_fallback`` — so non-streaming invocations are
        # observable from the first log line, not just streaming ones. A
        # distinct event name keeps non-stream calls out of stream dashboards.
        logging.info(
            "llm_gen_start",
            extra={
                "model": model,
                "provider": self.provider_name,
                "message_count": len(messages) if messages is not None else 0,
                "has_attachments": bool(has_attachments),
                "has_tools": bool(tools),
            },
        )

    def _emit_gen_finished_log(
        self,
        model,
        *,
        prompt_tokens,
        completion_tokens,
        latency_ms,
        cached_tokens=None,
        cache_write_tokens=None,
        error=None,
    ):
        # Non-streaming counterpart to ``_emit_stream_finished_log``. Paired
        # with ``llm_gen_start`` so cost dashboards can join start/finish for
        # non-streaming calls just as they do for streams. Token counts come
        # from ``gen_token_usage``: provider-exact when the vendor reported
        # usage (OpenAI-family chat + Responses), tiktoken estimates
        # otherwise; ``status`` is ``"error"`` when the call raised. A
        # distinct event name keeps non-stream calls out of stream
        # dashboards.
        extra = {
            "model": model,
            "provider": self.provider_name,
            "prompt_tokens": int(prompt_tokens),
            "completion_tokens": int(completion_tokens),
            "latency_ms": int(latency_ms),
            "status": "error" if error is not None else "ok",
        }
        if cached_tokens is not None:
            extra["cached_tokens"] = int(cached_tokens)
        if cache_write_tokens is not None:
            extra["cache_write_tokens"] = int(cache_write_tokens)
        if error is not None:
            extra["error_class"] = type(error).__name__
        logging.info("llm_gen_finished", extra=extra)

    def _emit_stream_start_log(self, model, messages, tools, has_attachments):
        # Stamped with ``self.provider_name`` so dashboards can group calls
        # by vendor; the fallback path emits its own copy on the fallback
        # instance so the actual responding provider is recorded.
        logging.info(
            "llm_stream_start",
            extra={
                "model": model,
                "provider": self.provider_name,
                "message_count": len(messages) if messages is not None else 0,
                "has_attachments": bool(has_attachments),
                "has_tools": bool(tools),
            },
        )

    def _emit_stream_finished_log(
        self,
        model,
        *,
        prompt_tokens,
        completion_tokens,
        latency_ms,
        cached_tokens=None,
        cache_write_tokens=None,
        error=None,
    ):
        # Paired with ``llm_stream_start`` so cost dashboards can sum tokens
        # by user/agent/provider. Token counts come from
        # ``stream_token_usage``: provider-exact when the vendor reported
        # usage (OpenAI-family via ``stream_options.include_usage`` and the
        # Responses API), tiktoken estimates for providers that don't.
        extra = {
            "model": model,
            "provider": self.provider_name,
            "prompt_tokens": int(prompt_tokens),
            "completion_tokens": int(completion_tokens),
            "latency_ms": int(latency_ms),
            "status": "error" if error is not None else "ok",
        }
        if cached_tokens is not None:
            extra["cached_tokens"] = int(cached_tokens)
        if cache_write_tokens is not None:
            extra["cache_write_tokens"] = int(cache_write_tokens)
        if error is not None:
            extra["error_class"] = type(error).__name__
        logging.info("llm_stream_finished", extra=extra)

    def gen_stream(self, model, messages, stream=True, tools=None, *args, **kwargs):
        # Attachments arrive as ``_usage_attachments`` from ``Agent._llm_gen``;
        # the ``stream_token_usage`` decorator pops that key, but the log
        # fires before the decorator runs so it's still in ``kwargs`` here.
        has_attachments = bool(
            kwargs.get("_usage_attachments") or kwargs.get("attachments")
        )
        self._emit_stream_start_log(model, messages, tools, has_attachments)
        decorators = [stream_cache, stream_token_usage]
        return self._execute_with_fallback(
            "_raw_gen_stream",
            decorators,
            model=model,
            messages=messages,
            stream=stream,
            tools=tools,
            *args,
            **kwargs,
        )

    @abstractmethod
    def _raw_gen(self, model, messages, stream, tools, *args, **kwargs):
        pass

    @abstractmethod
    def _raw_gen_stream(self, model, messages, stream, *args, **kwargs):
        pass

    def supports_tools(self):
        return hasattr(self, "_supports_tools") and callable(
            getattr(self, "_supports_tools")
        )

    def _supports_tools(self):
        raise NotImplementedError("Subclass must implement _supports_tools method")

    def supports_structured_output(self):
        """Check if the LLM supports structured output/JSON schema enforcement"""
        return hasattr(self, "_supports_structured_output") and callable(
            getattr(self, "_supports_structured_output")
        )

    def _supports_structured_output(self):
        return False

    def prepare_structured_output_format(self, json_schema, strict=True):
        """Prepare structured output format specific to the LLM provider.

        Overrides must record ``self._structured_output_source`` so a
        cross-provider fallback can re-prepare the schema in its own format.
        """
        _ = (json_schema, strict)
        return None

    def get_supported_attachment_types(self):
        """
        Return a list of MIME types supported by this LLM for file uploads.

        Returns:
            list: List of supported MIME types
        """
        return []

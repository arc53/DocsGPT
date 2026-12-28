"""Pydantic contract for ``agents.config.guardrails``.

Validation policy mirrors ``storage/db/source_config.py``: strict on write
(``model_validate`` raises), lenient on read (``parse`` falls back to
all-defaults so a malformed row never breaks a stream).
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Literal, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from docsgpt.agents.workflows.schemas import DEFAULT_WAIT, AskMode, WaitChoice
from docsgpt.analytics.config import AnalyticsConfig
from docsgpt.guardrails.types import ACTIONS_BY_STAGE, Action, Stage
from docsgpt.security.origins import canonical_origin

logger = logging.getLogger(__name__)

DEFAULT_BLOCK_MESSAGE = "Sorry, I can't help with that request."


def _reason(exc: Exception) -> str:
    """The operator-readable half of a pydantic validation error."""
    errors = getattr(exc, "errors", None)
    if callable(errors):
        try:
            return str(errors()[0].get("msg", exc)).replace("Value error, ", "")
        except Exception:
            pass
    return str(exc)

MODES = ("monitor_only", "scan_all")

# Bounds of ``AgentConfig.context_window_limit``. Below the floor the system
# prompt, tool definitions and a compression summary (up to 4,000 tokens)
# would cross the compression threshold on their own, compressing every turn.
MIN_CONTEXT_WINDOW_LIMIT = 16000
MAX_CONTEXT_WINDOW_LIMIT = 10_000_000
# Floor of ``AgentConfig.history_token_limit``. Below it a single turn with a
# tool call or two passes the limit, summarizing on nearly every message.
MIN_HISTORY_TOKEN_LIMIT = 4000
# Ceiling of ``AgentConfig.tool_search.threshold``.
MAX_TOOL_SEARCH_THRESHOLD = 1000
# Bounds of ``AgentConfig.max_tool_rounds``, as of ``MAX_TOOL_ITERATIONS``.
MIN_TOOL_ROUNDS = 1
MAX_TOOL_ROUNDS = 200
# Ceiling of ``AgentConfig.turn_deadline_seconds`` (one day); 0 sets no deadline.
MAX_TURN_DEADLINE_SECONDS = 86_400
# Ceiling of ``AgentConfig.max_search_calls``; 0 sets no limit.
MAX_SEARCH_CALLS = 1000


def _item_level(check: str) -> bool:
    from docsgpt.guardrails.guardrail_creator import GuardrailCreator

    try:
        return bool(GuardrailCreator.get(check).item_level)
    except ValueError:
        return False


class GuardrailControl(BaseModel):
    """One detector bound to one intervention point with one action."""

    model_config = ConfigDict(extra="forbid")

    check: str
    stage: Stage
    action: Action = Action.FLAG
    enabled: bool = True
    settings: Dict[str, Any] = {}

    @field_validator("check")
    @classmethod
    def _known_check(cls, value: str) -> str:
        from docsgpt.guardrails.guardrail_creator import GuardrailCreator

        key = (value or "").strip().lower()
        if not key:
            raise ValueError("check is required")
        if not GuardrailCreator.is_registered(key):
            raise ValueError(f"unknown check '{value}'")
        # GUARDRAILS_CHECKS_ENABLED is a deployment control, not a UI filter:
        # an operator who disallows ``moderation`` must not be egressing user
        # text to a vendor because someone wrote the config through the API.
        if key not in GuardrailCreator.enabled_keys():
            raise ValueError(f"check '{value}' is not enabled on this instance")
        return key

    @model_validator(mode="after")
    def _coherent(self) -> "GuardrailControl":
        from docsgpt.guardrails.guardrail_creator import GuardrailCreator

        check_cls = GuardrailCreator.get(self.check)
        if self.stage not in check_cls.supported_stages:
            supported = ", ".join(sorted(s.value for s in check_cls.supported_stages))
            raise ValueError(
                f"check '{self.check}' does not support stage '{self.stage.value}' "
                f"(supported: {supported})"
            )
        if self.action not in ACTIONS_BY_STAGE[self.stage]:
            allowed = ", ".join(sorted(a.value for a in ACTIONS_BY_STAGE[self.stage]))
            raise ValueError(
                f"action '{self.action.value}' is not valid at stage "
                f"'{self.stage.value}' (allowed: {allowed})"
            )
        if self.action is Action.REDACT and not check_cls.supports_redaction:
            raise ValueError(f"check '{self.check}' cannot redact; it reports no spans")
        self.settings = check_cls.validate_settings(self.settings or {})
        return self


class GuardrailsConfig(BaseModel):
    """Per-agent guardrails contract."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    mode: str = "monitor_only"
    fail_open: bool = True
    timeout_ms: int = 2000
    block_message: str = DEFAULT_BLOCK_MESSAGE
    controls: List[GuardrailControl] = []

    @field_validator("mode")
    @classmethod
    def _known_mode(cls, value: str) -> str:
        key = (value or "monitor_only").strip().lower()
        if key not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)}")
        return key

    @field_validator("timeout_ms")
    @classmethod
    def _bounded_timeout(cls, value: int) -> int:
        if value < 100:
            raise ValueError("must be >= 100")
        if value > 60000:
            raise ValueError("must be <= 60000")
        return value

    @field_validator("block_message")
    @classmethod
    def _bounded_message(cls, value: str) -> str:
        text = (value or "").strip() or DEFAULT_BLOCK_MESSAGE
        if len(text) > 500:
            raise ValueError("must be <= 500 characters")
        return text

    @field_validator("controls")
    @classmethod
    def _unique_controls(cls, value: List[GuardrailControl]) -> List[GuardrailControl]:
        if len(value) > 50:
            raise ValueError("at most 50 controls")
        seen = set()
        for control in value:
            key = (control.check, control.stage)
            if key in seen:
                raise ValueError(
                    f"duplicate control for check '{control.check}' at stage "
                    f"'{control.stage.value}'"
                )
            seen.add(key)
        return value

    def controls_for(self, stage: Stage, item_level: Optional[bool] = None) -> List[GuardrailControl]:
        """Enabled controls for ``stage``, honouring ``mode``.

        ``monitor_only`` degrades every action to a log-only flag, which is the
        supported rollout path: turn checks on, watch what they would have
        done, then promote.

        Args:
            stage: The stage.
            item_level: ``True`` for only the checks that score items one by
                one (``GuardrailCheck.item_level``, and every check on
                attached files), ``False`` for only the others, ``None`` for
                both.
        """
        if not self.enabled:
            return []
        selected = [c for c in self.controls if c.enabled and c.stage == stage]
        if item_level is not None:
            selected = [c for c in selected if (stage is Stage.ATTACHMENT or _item_level(c.check)) is item_level]
        if self.mode != "scan_all":
            return [c.model_copy(update={"action": Action.FLAG}) for c in selected]
        return selected

    def has_any(self, stage: Stage) -> bool:
        return bool(self.controls_for(stage))

    @classmethod
    def parse(cls, raw: Optional[dict]) -> "GuardrailsConfig":
        """Lenient read: never raises, so a bad row can't break a stream.

        A control that stopped validating — its check disallowed by
        ``GUARDRAILS_CHECKS_ENABLED``, or renamed/removed in an upgrade — is
        dropped on its own. Discarding the whole config instead turned one
        stale control into "this agent has no guardrails at all", so an
        operator *tightening* the allowlist silently stripped every remaining
        control from every affected agent.
        """
        if not raw or not isinstance(raw, dict):
            return cls()
        try:
            return cls.model_validate(raw)
        except Exception:
            return cls._salvage(raw)

    @classmethod
    def _salvage(cls, raw: dict) -> "GuardrailsConfig":
        """Re-validate control by control, keeping the ones that still pass."""
        rest = {key: value for key, value in raw.items() if key != "controls"}
        entries = raw.get("controls")
        kept: List[Any] = []
        dropped: List[str] = []
        if isinstance(entries, list):
            for entry in entries:
                try:
                    GuardrailControl.model_validate(entry)
                except Exception as exc:
                    label = entry.get("check") if isinstance(entry, dict) else "?"
                    stage = entry.get("stage") if isinstance(entry, dict) else "?"
                    dropped.append(f"{label}:{stage} — {_reason(exc)}")
                    continue
                kept.append(entry)
        try:
            parsed = cls.model_validate({**rest, "controls": kept})
        except Exception:
            logger.warning(
                "Agent guardrails config is unusable and is being ignored; "
                "this agent runs unguarded until it is re-saved"
            )
            return cls()
        if dropped:
            logger.warning(
                "Dropped %d unusable guardrail control(s); %d still active: %s",
                len(dropped),
                len(kept),
                "; ".join(dropped),
            )
        return parsed


#: Most people the unattended-approval setting may name.
MAX_UNATTENDED_PEOPLE = 50


class UnattendedAsk(BaseModel):
    """Who a run with nobody in the chat asks to approve a tool call (``UnattendedApprovals.ask``).

    The Ask a Person step's ``ask`` shape: ``starter`` is whoever set the
    schedule (else the team's Admins; in Personal the owner), ``roles`` the
    team's Admins, ``people`` the named members of the team.
    """

    model_config = ConfigDict(extra="forbid")

    mode: AskMode = "starter"
    role: Literal["admin"] = "admin"
    people: List[str] = []

    @field_validator("people")
    @classmethod
    def _check_people(cls, value: List[str]) -> List[str]:
        if len(value) > MAX_UNATTENDED_PEOPLE:
            raise ValueError(f"people accepts at most {MAX_UNATTENDED_PEOPLE} people")
        if any(not isinstance(p, str) or not p.strip() for p in value):
            raise ValueError("people must be user ids")
        return list(dict.fromkeys(p.strip() for p in value))


class UnattendedApprovals(BaseModel):
    """What a scheduled, webhook or API run does at a tool call that needs approval.

    ``deny`` (the default, and what a missing setting means) answers the call
    with a refusal and the run goes on; ``ask`` makes a ``tool`` request in
    Activity (``ask``: who; ``wait``: how long, as an Ask a Person step) and
    the run waits for the answer.
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["deny", "ask"] = "deny"
    ask: UnattendedAsk = UnattendedAsk()
    wait: WaitChoice = DEFAULT_WAIT


class ToolSearchConfig(BaseModel):
    """An agent's own tool search choice; an unset field keeps the instance setting."""

    model_config = ConfigDict(extra="forbid")

    enabled: Optional[StrictBool] = None
    threshold: Optional[StrictInt] = Field(default=None, ge=1, le=MAX_TOOL_SEARCH_THRESHOLD)


class ToolScriptConfig(BaseModel):
    """An agent's own choice of offering ``run_tool_script``; unset keeps the instance setting."""

    model_config = ConfigDict(extra="forbid")

    enabled: Optional[StrictBool] = None


class MemoryConfig(BaseModel):
    """What an agent does with its Memory tool by itself (``docsgpt.memory``); each switch is independent.

    The two automatic writers call a model in the background, so they are off
    until someone turns them on. ``search`` only offers the tool one more
    read action, so it is on. An agent saved before this block existed reads
    as the defaults.
    """

    model_config = ConfigDict(extra="forbid")

    #: Review a finished turn in the background and save what is worth keeping.
    update_after_conversation: StrictBool = False
    #: Keep the original messages a compression is about to summarize, and save from them in the background.
    save_before_compression: StrictBool = False
    #: Offer the ``memory_search`` action.
    search: StrictBool = True


class AgentConfig(BaseModel):
    """Per-agent behavior contract stored in ``agents.config``."""

    model_config = ConfigDict(extra="forbid")

    guardrails: GuardrailsConfig = GuardrailsConfig()
    # Write actions on credentials the owner holds (a connected account, a
    # saved API tool key, a stored secret, an MCP sign-in) that someone who
    # can't approve for the owner may run: an API-key or widget caller, a
    # public-link user, and schedules either of them set. Any other such
    # write is refused for them. ``tool_id:action``.
    api_write_allowlist: List[str] = []
    # Conversation analytics (``docsgpt.analytics``): the owner's labelling
    # choices, not policy, so ``_policy_changed`` leaves them out.
    analytics: AnalyticsConfig = AnalyticsConfig()
    # What the agent does with its Memory tool by itself. Behaviour, not
    # policy: ``_policy_changed`` leaves it out too.
    memory: MemoryConfig = MemoryConfig()
    # Browser origins that may call the agent with its API key. While
    # ``restrict_origins`` is on, a keyed request must come from one of these
    # or a trusted origin (``docsgpt/api/agent_origins.py``); turning it off
    # keeps the list.
    restrict_origins: bool = False
    allowed_origins: List[str] = []

    @field_validator("allowed_origins")
    @classmethod
    def _check_origins(cls, value: List[str]) -> List[str]:
        if len(value) > 100:
            raise ValueError("allowed_origins accepts at most 100 origins")
        cleaned: List[str] = []
        for entry in value:
            origin = canonical_origin(entry)
            if origin not in cleaned:
                cleaned.append(origin)
        return cleaned

    @model_validator(mode="after")
    def _origins_listed(self) -> "AgentConfig":
        if self.restrict_origins and not self.allowed_origins:
            raise ValueError("restrict_origins needs at least one entry in allowed_origins")
        return self

    def origin_allowed(self, origin: Optional[str], trusted: List[str]) -> bool:
        """Whether a request from ``origin`` may use the agent's API key.

        Args:
            origin: The request's normalized origin, or None when it sent none.
            trusted: Origins every restricted agent accepts (normalized).

        Returns:
            True when the agent is unrestricted or ``origin`` is listed.
        """
        if not self.restrict_origins:
            return True
        return origin is not None and (origin in self.allowed_origins or origin in trusted)
    # Most tokens of history, documents and tool results one request of this
    # agent fills, below the model's own window (``get_context_budget``).
    # None uses the whole window.
    context_window_limit: Optional[StrictInt] = None
    # Most tokens of earlier messages a request replays word for word. Past
    # it, the older messages are summarized and the newest half stay
    # (``CompressionOrchestrator``). None summarizes only near the window.
    history_token_limit: Optional[StrictInt] = None
    # A tool call that needs approval in a scheduled, webhook or API run:
    # denied (None, or ``mode: deny``) or asked in Activity. ``docsgpt.agents.unattended_approvals``.
    unattended_approvals: Optional[UnattendedApprovals] = None
    # Tool search for this agent (``docsgpt.agents.tool_search``); None keeps
    # the instance's TOOL_SEARCH_ENABLED and TOOL_SEARCH_THRESHOLD. No UI.
    tool_search: Optional[ToolSearchConfig] = None
    # Tool scripts for this agent (``docsgpt.agents.tool_scripts``); None keeps
    # the instance's TOOL_SCRIPT_ENABLED. No UI.
    tool_script: Optional[ToolScriptConfig] = None
    # Tool-call rounds one turn of this agent may run before it answers
    # without tools; None keeps the instance's MAX_TOOL_ITERATIONS. Set in the
    # agent form's advanced settings.
    max_tool_rounds: Optional[StrictInt] = None
    # Wall-clock seconds one turn's tool loop may run before it answers
    # without tools; 0 sets no deadline, None keeps the instance's
    # AGENT_TURN_DEADLINE_SECONDS. Set in the agent form's advanced settings.
    turn_deadline_seconds: Optional[StrictInt] = None
    # internal_search calls one turn of this agent may run; 0 sets no limit,
    # None keeps the instance's INTERNAL_SEARCH_MAX_CALLS. Set in the agent
    # form's advanced settings.
    max_search_calls: Optional[StrictInt] = None

    @field_validator("max_search_calls")
    @classmethod
    def _bounded_max_search_calls(cls, value: Optional[int]) -> Optional[int]:
        if value is None:
            return None
        if value < 0 or value > MAX_SEARCH_CALLS:
            raise ValueError(f"max_search_calls must be between 0 and {MAX_SEARCH_CALLS:,}")
        return value

    @field_validator("max_tool_rounds")
    @classmethod
    def _bounded_max_tool_rounds(cls, value: Optional[int]) -> Optional[int]:
        if value is None:
            return None
        if value < MIN_TOOL_ROUNDS or value > MAX_TOOL_ROUNDS:
            raise ValueError(f"max_tool_rounds must be between {MIN_TOOL_ROUNDS} and {MAX_TOOL_ROUNDS}")
        return value

    @field_validator("turn_deadline_seconds")
    @classmethod
    def _bounded_turn_deadline_seconds(cls, value: Optional[int]) -> Optional[int]:
        if value is None:
            return None
        if value < 0 or value > MAX_TURN_DEADLINE_SECONDS:
            raise ValueError(f"turn_deadline_seconds must be between 0 and {MAX_TURN_DEADLINE_SECONDS:,}")
        return value

    @field_validator("context_window_limit")
    @classmethod
    def _bounded_context_window_limit(cls, value: Optional[int]) -> Optional[int]:
        if value is None:
            return None
        if value < MIN_CONTEXT_WINDOW_LIMIT:
            raise ValueError(f"context_window_limit must be at least {MIN_CONTEXT_WINDOW_LIMIT:,} tokens")
        if value > MAX_CONTEXT_WINDOW_LIMIT:
            raise ValueError(f"context_window_limit must be at most {MAX_CONTEXT_WINDOW_LIMIT:,} tokens")
        return value

    @field_validator("history_token_limit")
    @classmethod
    def _bounded_history_token_limit(cls, value: Optional[int]) -> Optional[int]:
        if value is None:
            return None
        if value < MIN_HISTORY_TOKEN_LIMIT:
            raise ValueError(f"history_token_limit must be at least {MIN_HISTORY_TOKEN_LIMIT:,} tokens")
        if value > MAX_CONTEXT_WINDOW_LIMIT:
            raise ValueError(f"history_token_limit must be at most {MAX_CONTEXT_WINDOW_LIMIT:,} tokens")
        return value

    @model_validator(mode="after")
    def _history_below_context(self) -> "AgentConfig":
        history, context = self.history_token_limit, self.context_window_limit
        if history is not None and context is not None and history >= context:
            raise ValueError("history_token_limit must be below context_window_limit")
        return self

    @field_validator("api_write_allowlist")
    @classmethod
    def _check_allowlist(cls, value: List[str]) -> List[str]:
        if len(value) > 200:
            raise ValueError("api_write_allowlist accepts at most 200 actions")
        cleaned = []
        for entry in value:
            tool_id, _, action = str(entry).partition(":")
            if not tool_id.strip() or not action.strip():
                raise ValueError("api_write_allowlist entries must be 'tool_id:action'")
            cleaned.append(f"{tool_id.strip()}:{action.strip()}")
        return sorted(set(cleaned))

    @classmethod
    def parse(cls, raw: Optional[dict]) -> "AgentConfig":
        """Lenient read: never raises, so a bad row can't break a stream."""
        if not raw or not isinstance(raw, dict):
            return cls()
        try:
            return cls.model_validate(raw)
        except Exception:
            # Each block is salvaged on its own, so a malformed guardrails or
            # analytics block (or an unknown key) keeps a valid allowlist. Only
            # a bad allowlist falls back to none: the safe side. For origins the
            # safe side is the opposite, so a restriction stays on and keeps
            # every entry that still parses.
            try:
                allowlist = cls.model_validate({"api_write_allowlist": raw.get("api_write_allowlist") or []})
            except Exception:
                allowlist = cls()
            return cls.model_construct(
                guardrails=GuardrailsConfig.parse(raw.get("guardrails")),
                api_write_allowlist=allowlist.api_write_allowlist,
                analytics=AnalyticsConfig.parse(raw.get("analytics")),
                memory=memory_config_of(raw),
                restrict_origins="restrict_origins" in raw and _salvage_flag(raw["restrict_origins"]),
                allowed_origins=_salvage_origins(raw.get("allowed_origins")),
                context_window_limit=context_window_limit_of(raw),
                history_token_limit=history_token_limit_of(raw),
                unattended_approvals=unattended_approvals_of(raw),
                tool_search=tool_search_of(raw),
                tool_script=tool_script_of(raw),
                max_tool_rounds=max_tool_rounds_of(raw),
                turn_deadline_seconds=turn_deadline_seconds_of(raw),
                max_search_calls=max_search_calls_of(raw),
            )



def _salvage_flag(raw: Any) -> bool:
    """A stored ``restrict_origins`` read as a write reads it (``"false"`` is off).

    A value that is no boolean at all, ``null`` included, keeps the restriction
    on: the safe side. Only a missing field means off, and the caller decides
    that before calling.
    """
    if raw is None:
        return True
    try:
        return TypeAdapter(bool).validate_python(raw)
    except ValidationError:
        return True


def _salvage_origins(raw: Any) -> List[str]:
    """The entries of ``allowed_origins`` that pass the same check as a write.

    A lenient parse would turn ``https://b.com/path`` into ``https://b.com``,
    allowing a site nobody listed in that form; a bad entry is dropped instead.
    """
    if not isinstance(raw, list):
        return []
    kept: List[str] = []
    for entry in raw:
        try:
            origin = canonical_origin(entry) if isinstance(entry, str) else None
        except ValueError:
            continue
        if origin and origin not in kept:
            kept.append(origin)
    return kept


def context_window_limit_of(raw: Optional[dict]) -> Optional[int]:
    """The context limit in a stored ``agents.config``, without validating the rest.

    Lenient like ``AgentConfig.parse``: a missing or invalid value is None,
    which leaves the model's whole window.

    Args:
        raw: The agent's stored ``config``.

    Returns:
        The limit in tokens, or None.
    """
    if not isinstance(raw, dict):
        return None
    try:
        return AgentConfig.model_validate(
            {"context_window_limit": raw.get("context_window_limit")}
        ).context_window_limit
    except Exception:
        return None


def unattended_approvals_of(raw: Optional[dict]) -> Optional[UnattendedApprovals]:
    """The unattended-approval setting in a stored ``agents.config``, without validating the rest.

    Lenient like ``context_window_limit_of``: a missing or invalid value is
    None, which denies (the safe side: nobody is asked, nothing waits).

    Args:
        raw: The agent's stored ``config``.

    Returns:
        The setting, or None.
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("unattended_approvals"), dict):
        return None
    try:
        return UnattendedApprovals.model_validate(raw["unattended_approvals"])
    except Exception:
        return None


def memory_config_of(raw: Optional[dict]) -> MemoryConfig:
    """The memory switches in a stored ``agents.config``, without validating the rest.

    Read switch by switch: a value that is no boolean falls back to its own
    default, and leaves the other switches as they were saved.

    Args:
        raw: The agent's stored ``config``.

    Returns:
        The switches; the defaults when none are stored.
    """
    block = raw.get("memory") if isinstance(raw, dict) else None
    if not isinstance(block, dict):
        return MemoryConfig()
    return MemoryConfig(
        **{key: block[key] for key in MemoryConfig.model_fields if isinstance(block.get(key), bool)}
    )


def tool_search_of(raw: Optional[dict]) -> Optional[ToolSearchConfig]:
    """The tool search choice in a stored ``agents.config``, or None when missing or invalid."""
    if not isinstance(raw, dict) or not isinstance(raw.get("tool_search"), dict):
        return None
    try:
        return ToolSearchConfig.model_validate(raw["tool_search"])
    except Exception:
        return None


def tool_script_of(raw: Optional[dict]) -> Optional[ToolScriptConfig]:
    """The tool script choice in a stored ``agents.config``, or None when missing or invalid."""
    if not isinstance(raw, dict) or not isinstance(raw.get("tool_script"), dict):
        return None
    try:
        return ToolScriptConfig.model_validate(raw["tool_script"])
    except Exception:
        return None


def max_tool_rounds_of(raw: Optional[dict]) -> Optional[int]:
    """The tool round cap in a stored ``agents.config``, without validating the rest.

    Lenient like ``context_window_limit_of``: a missing or invalid value is
    None, which keeps the instance's ``MAX_TOOL_ITERATIONS``.

    Args:
        raw: The agent's stored ``config``.

    Returns:
        The cap in rounds, or None.
    """
    if not isinstance(raw, dict):
        return None
    try:
        return AgentConfig.model_validate({"max_tool_rounds": raw.get("max_tool_rounds")}).max_tool_rounds
    except Exception:
        return None


def turn_deadline_seconds_of(raw: Optional[dict]) -> Optional[int]:
    """The turn deadline in a stored ``agents.config``, without validating the rest.

    Lenient like ``context_window_limit_of``: a missing or invalid value is
    None, which keeps the instance's ``AGENT_TURN_DEADLINE_SECONDS``.

    Args:
        raw: The agent's stored ``config``.

    Returns:
        The deadline in seconds (0 for none), or None.
    """
    if not isinstance(raw, dict):
        return None
    try:
        return AgentConfig.model_validate(
            {"turn_deadline_seconds": raw.get("turn_deadline_seconds")}
        ).turn_deadline_seconds
    except Exception:
        return None


def max_search_calls_of(raw: Optional[dict]) -> Optional[int]:
    """The search call limit in a stored ``agents.config``, without validating the rest.

    Lenient like ``context_window_limit_of``: a missing or invalid value is
    None, which keeps the instance's ``INTERNAL_SEARCH_MAX_CALLS``.

    Args:
        raw: The agent's stored ``config``.

    Returns:
        The limit in calls (0 for none), or None.
    """
    if not isinstance(raw, dict):
        return None
    try:
        return AgentConfig.model_validate({"max_search_calls": raw.get("max_search_calls")}).max_search_calls
    except Exception:
        return None


def history_token_limit_of(raw: Optional[dict]) -> Optional[int]:
    """The history limit in a stored ``agents.config``, without validating the rest.

    Lenient like ``context_window_limit_of``: a missing or invalid value is
    None, which summarizes only near the context window. So is a limit not
    below the context limit, which fails the pair check on save.

    Args:
        raw: The agent's stored ``config``.

    Returns:
        The limit in tokens, or None.
    """
    if not isinstance(raw, dict):
        return None
    try:
        history = AgentConfig.model_validate(
            {"history_token_limit": raw.get("history_token_limit")}
        ).history_token_limit
    except Exception:
        return None
    context = context_window_limit_of(raw)
    if history is not None and context is not None and history >= context:
        return None
    return history

import copy
import json
import logging
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Dict, Generator, Iterable, List, Optional, Set, Tuple, Union

from docsgpt.core.run_budget import is_budget_exhausted
from docsgpt.agents.tool_executor import (
    SEARCH_LIMIT_RESULT,
    SEARCH_TOOLS,
    record_refused_call,
    take_search_call,
    trace_unexecuted_tool_call,
)
from docsgpt.agents.tools import ask_user
from docsgpt.agents.tools.show_visual import SHOW_VISUAL
from docsgpt.background.handoff import CONTROL_ARGS
from docsgpt.error import bounded_error_text
from docsgpt.llm.base import OUTPUT_TOKENS_WANTED, cut_off, responder
from docsgpt.llm.deadlines import is_call_started
from docsgpt.logging import build_stack_data
from docsgpt.visuals.pages import without_pages

logger = logging.getLogger(__name__)


# Cap the agent tool-call loop. Without this an LLM that keeps
# requesting more tool calls (preview models, sparse tool results,
# under-specified prompts) can chain searches indefinitely and the
# stream never finalises. 25 mirrors Dify's default; the cap in force
# is the agent's ``config.max_tool_rounds``, else
# ``settings.MAX_TOOL_ITERATIONS``, which defaults to this.
MAX_TOOL_ITERATIONS = 25

# Notes the loop adds to the conversation. They are statements, not commands:
# an imperative note next to quoted document text ("you must", "do not") has
# been refused by a provider's content filter as a jailbreak attempt.
_FINALIZE_INSTRUCTION = (
    "The tool call limit for this turn was reached, so no more tools are available. "
    "The answer follows from the results above."
)
_DEADLINE_NOTE = (
    "The time limit for this turn was reached, so no more tools are available. "
    "The answer follows from the results above."
)
_CONTEXT_LIMIT_NOTE = (
    "The context window limit was reached, so no more tools are available. "
    "The answer follows from the work completed so far."
)
# Loop detection: a round of tool calls repeating the previous one, or a
# cycle of up to ``_LOOP_MAX_CYCLE`` rounds, ``_LOOP_REPEATS`` times in a row.
_LOOP_REPEATS = 3
_LOOP_MAX_CYCLE = 3
_LOOP_WARNING = (
    "The last tool calls repeat earlier calls with the same arguments; "
    "repeating them again returns the same results."
)
_LOOP_STOP_INSTRUCTION = (
    "The same tool calls were repeated again, so no more tools are available. "
    "The answer follows from the results above."
)
_SEARCH_LIMIT_NOTE = (
    "The search limit for this turn was reached, so no more tools are available. "
    "The answer follows from the results above."
)
# The result of a search call made past the turn's search limit (not run).
_SEARCH_LIMIT_RESULT = SEARCH_LIMIT_RESULT
# The result of a call the end of the answer cut off (not run), the first time in a turn and after that.
CUT_OFF_RESULT = (
    "Not run: the answer was cut off before this call's arguments were complete, usually at its output limit. "
    "The call can be made once more, with shorter arguments."
)
_CUT_OFF_AGAIN_RESULT = (
    "Not run: this call was cut off again before it was complete, so no more tools are available. "
    "The answer continues as text."
)
# The same, for the reader.
_CUT_OFF_REASON = "The model's answer was cut off before this call was complete, so it did not run."
# A tool call answered from an earlier identical call of the turn.
_DUPLICATE_CALL_NOTE = "This call repeats an earlier call in this turn with the same arguments; its result was:"
# What a tool result the provider's content filter refused is replaced with.
_WITHHELD_RESULT = "This result was withheld: the model provider's content filter refused it."
_CONTENT_FILTER_NOTE = (
    "Some tool results above were withheld because the model provider's content filter refused them, "
    "so no more tools are available. The answer follows from the results that remain."
)
# Loop notes a later note replaces when it would follow one directly.
_TRAILING_NOTES = frozenset(
    {
        _FINALIZE_INSTRUCTION,
        _DEADLINE_NOTE,
        _CONTEXT_LIMIT_NOTE,
        _SEARCH_LIMIT_NOTE,
        _LOOP_STOP_INSTRUCTION,
        _LOOP_WARNING,
    }
)
# Tools whose results do not change within a turn: a repeated call with the
# same arguments is answered from the earlier one instead of running again.
# Stateful tools (memory, todo, notes, check_job, code execution) stay out.
_STABLE_RESULT_TOOLS = frozenset({"internal_search"})
# Tools whose calls count against the turn's search limit (``_max_search_calls``).
_SEARCH_TOOLS = SEARCH_TOOLS
# Tool-call rounds of a turn whose documents the agent's search model chose, when it can only search:
# one to complete them, then the answer.
SCOUTED_TOOL_ROUNDS = 1


def _now() -> float:
    """The monotonic clock the turn deadline reads."""
    return time.monotonic()


def _non_negative_int(value: Any) -> Optional[int]:
    """``value`` when it is a non-negative int (not a bool), else None."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _max_tool_iterations(agent: Any = None) -> int:
    """The tool-call rounds one turn may run.

    Args:
        agent: The agent running the turn; its ``max_tool_rounds`` (from
            ``config.max_tool_rounds``) wins when set. An agent that can
            only search (``only_searches``) and whose search model already
            chose the documents (``documents_scouted``) gets
            ``SCOUTED_TOOL_ROUNDS``.

    Returns:
        The agent's cap, else ``settings.MAX_TOOL_ITERATIONS``.
    """
    own = _non_negative_int(getattr(agent, "max_tool_rounds", None))
    if own:
        return own
    if getattr(agent, "documents_scouted", False) is True and getattr(agent, "only_searches", False) is True:
        return SCOUTED_TOOL_ROUNDS
    from docsgpt.core.settings import settings

    return int(settings.MAX_TOOL_ITERATIONS)


def _turn_deadline_seconds(agent: Any = None) -> int:
    """Seconds one turn's tool loop may run before the answer is forced; 0 for no deadline.

    Args:
        agent: The agent running the turn; its ``turn_deadline_seconds`` (from
            ``config.turn_deadline_seconds``, 0 included) wins when set.

    Returns:
        The agent's deadline, else ``settings.AGENT_TURN_DEADLINE_SECONDS``.
    """
    own = _non_negative_int(getattr(agent, "turn_deadline_seconds", None))
    if own is not None:
        return own
    from docsgpt.core.settings import settings

    return _non_negative_int(getattr(settings, "AGENT_TURN_DEADLINE_SECONDS", 0)) or 0


def _max_search_calls(agent: Any = None) -> int:
    """Search calls (``_SEARCH_TOOLS``) one turn may run; 0 for no limit.

    Args:
        agent: The agent running the turn; its ``max_search_calls`` (from
            ``config.max_search_calls``, 0 included) wins when set.

    Returns:
        The agent's limit, else ``settings.INTERNAL_SEARCH_MAX_CALLS``.
    """
    own = _non_negative_int(getattr(agent, "max_search_calls", None))
    if own is not None:
        return own
    from docsgpt.core.settings import settings

    return _non_negative_int(getattr(settings, "INTERNAL_SEARCH_MAX_CALLS", 0)) or 0


def _is_content_refusal(exc: BaseException, *, chained: bool = True) -> bool:
    """Whether ``exc``, or an error it was raised from, is a provider's content refusal.

    A fallback model failing after the primary was refused raises its own
    error, chained to the refusal, so the chain is followed a few links.
    ``chained=False`` looks at ``exc`` alone: whether this very error is the refusal.
    """
    from docsgpt.monitors.judge import is_content_refusal

    current: Optional[BaseException] = exc
    for _ in range(4 if chained else 1):
        if current is None:
            return False
        if is_content_refusal(current):
            return True
        current = current.__cause__ or current.__context__
    return False


# Starts of a search result that reports a failure in its text (``internal_search``):
# kept out of the repeated-call cache, so a later identical call runs again.
_FAILED_RESULT_PREFIXES = (
    "Search failed:",
    "Reading failed:",
    "Listing failed:",
    "The search did not finish",
)
# The same, anywhere in the text: a search where only some sources answered.
_FAILED_RESULT_MARKERS = ("not every source could be searched", "Some sources could not be searched")


def _is_failed_result(result: Any) -> bool:
    """Whether a tool result reports, in its text, that the call failed or timed out."""
    if not isinstance(result, str):
        return False
    text = result.lstrip()
    return text.startswith(_FAILED_RESULT_PREFIXES) or any(marker in text for marker in _FAILED_RESULT_MARKERS)


def _parsed_arguments(arguments: Any) -> Optional[Any]:
    """A call's arguments as parsed JSON, or None when they do not parse."""
    if isinstance(arguments, str):
        if not arguments.strip():
            return {}
        try:
            return json.loads(arguments)
        except ValueError:
            return None
    return arguments if arguments is not None else {}


class ToolLoopDetector:
    """Spots a turn whose tool rounds repeat: the same calls with the same arguments, or a short cycle of them.

    ``record`` returns ``"warn"`` the first time a loop is seen, ``"stop"`` when the
    loop is still going on a later round, and ``None`` otherwise.
    """

    def __init__(self):
        self.rounds: List[tuple] = []
        self.warned = False
        self.stopped = False

    @staticmethod
    def _signature(call: "ToolCall") -> tuple:
        args = call.arguments
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except ValueError:
                pass
        try:
            args_key = json.dumps(args, sort_keys=True, default=str)
        except (TypeError, ValueError):
            args_key = repr(args)
        return (call.name or "", args_key)

    def _cycle(self) -> Optional[int]:
        for period in range(1, _LOOP_MAX_CYCLE + 1):
            span = period * _LOOP_REPEATS
            if len(self.rounds) < span:
                break
            tail = self.rounds[-span:]
            if all(tail[i] == tail[i + period] for i in range(span - period)):
                return period
        return None

    def record(self, calls: Iterable["ToolCall"]) -> Optional[str]:
        """Add one round's calls and say whether the turn is looping.

        Args:
            calls: The tool calls the model made this round.

        Returns:
            ``"warn"``, ``"stop"`` or None.
        """
        self.rounds.append(tuple(sorted(self._signature(c) for c in calls)))
        period = self._cycle()
        if period is None:
            return None
        action = "stop" if self.warned else "warn"
        self.warned = True
        self.stopped = action == "stop"
        logger.warning(
            "agent tool loop detected (cycle of %d round(s) repeated %d times, round %d, tools %s); %s",
            period,
            _LOOP_REPEATS,
            len(self.rounds),
            sorted({name for round_ in self.rounds[-period:] for name, _ in round_}),
            "warning the model" if action == "warn" else "forcing finalize",
        )
        return action


# A string this short is never cut by JSON-aware trimming: a status, a name,
# an id or the text field of a record, the parts the model needs whole.
_JSON_TRIM_MIN_STRING_CHARS = 1000


def _exact_float(text: str) -> float:
    """Parse a JSON number, refusing one a float cannot hold exactly.

    Raises:
        ValueError: The number has more digits than a float keeps, so
            re-encoding it would change the value the tool returned.
    """
    value = float(text)
    if Decimal(text) != Decimal(repr(value)):
        raise ValueError("number needs more precision than a float keeps")
    return value


def _parse_json_result(tool_response: Any) -> Any:
    """Return the JSON value of a tool result.

    Args:
        tool_response: A tool result: a dict, list or tuple, or text.

    Returns:
        The result with PG-native values made JSON-safe, the parsed value of
        text holding a JSON object or array, or ``None`` for anything else
        (including text with a number a float cannot hold exactly).
    """
    if isinstance(tool_response, str):
        if tool_response.lstrip()[:1] not in ("{", "["):
            return None
        try:
            return json.loads(tool_response, parse_float=_exact_float)
        except (ValueError, RecursionError):
            return None
    if isinstance(tool_response, (dict, list, tuple)):
        from docsgpt.storage.db.serialization import coerce_pg_native

        return coerce_pg_native(tool_response)
    return None


def _longest_list_and_string(value: Any) -> tuple[int, int]:
    """Return the length of the longest list and of the longest string value anywhere in ``value``.

    Args:
        value: A parsed JSON value.

    Returns:
        ``(longest list length, longest string length)``, 0 when there is none.
    """
    if isinstance(value, str):
        return 0, len(value)
    if isinstance(value, dict):
        sizes = [_longest_list_and_string(item) for item in value.values()]
    elif isinstance(value, list):
        sizes = [(len(value), 0)] + [_longest_list_and_string(item) for item in value]
    else:
        return 0, 0
    return max((size[0] for size in sizes), default=0), max((size[1] for size in sizes), default=0)


def _shrink_json(value: Any, max_items: Optional[int], max_chars: int, cuts: set[str]) -> Any:
    """Return a copy of ``value`` with lists and string values shortened, each cut marked in place.

    Args:
        value: A parsed JSON value.
        max_items: Items a list keeps; ``None`` keeps every item.
        max_chars: Characters a string value keeps.
        cuts: Collects ``"items"`` and ``"chars"`` for the kinds of cut made.

    Returns:
        The shortened copy; dict keys and every value that fits are kept as they are.
    """
    if isinstance(value, dict):
        return {key: _shrink_json(item, max_items, max_chars, cuts) for key, item in value.items()}
    if isinstance(value, list):
        kept = [_shrink_json(item, max_items, max_chars, cuts) for item in value[:max_items]]
        omitted = len(value) - len(kept)
        if omitted:
            cuts.add("items")
            kept.append(f"[... {omitted} more item{'s' if omitted != 1 else ''} not shown]")
        return kept
    if isinstance(value, str) and len(value) > max_chars:
        cuts.add("chars")
        return f"{value[:max_chars]}[... {len(value) - max_chars} more characters not shown]"
    return value


def _largest_fitting(low: int, high: int, fits: Callable[[int], bool]) -> int:
    """Return the largest ``n`` in ``[low, high]`` with ``fits(n)``, given that ``fits(low)`` holds."""
    while low < high:
        middle = (low + high + 1) // 2
        if fits(middle):
            low = middle
        else:
            high = middle - 1
    return low


def _trim_json_for_llm(
    tool_response: Any,
    tokens: int,
    max_tokens: int,
    chars_per_token: float,
    redact: Optional[Callable[[Any], Any]] = None,
) -> Optional[str]:
    """Shorten a JSON tool result to ``max_tokens`` and keep it valid JSON.

    Long strings are shortened first, down to ``_JSON_TRIM_MIN_STRING_CHARS``
    characters, so every record survives when only a blob was too long; then
    lists keep their first items. Keys and short values are never cut. A
    note after the JSON tells the model what was cut. Sizes are picked on
    character length; a few candidates are tokenized to land under the cap.

    Args:
        tool_response: The tool result.
        tokens: Its token count.
        max_tokens: The per-result token limit.
        chars_per_token: Characters per token measured on the result.
        redact: Applied to the parsed value before it is re-encoded, so a
            secret the tool echoed in escaped form is still caught.

    Returns:
        The JSON text and its note, or ``None`` when the result is not a JSON
        object or array, or does not fit with every list emptied and every
        long string shortened (a wide dict of short values, a cap smaller
        than the note), or holds a lone surrogate or a number a float cannot
        keep exactly. ``NaN`` and infinite numbers, which JSON has no form
        for, raise ``ValueError``.
    """
    from docsgpt.utils import num_tokens_from_string

    value = _parse_json_result(tool_response)
    if value is None:
        return None
    if redact is not None:
        value = redact(value)
    try:
        # A lone surrogate escape (half an emoji) has no UTF-8 form, and the
        # request would fail to encode; the text cut keeps the escape instead.
        json.dumps(value, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        return None
    longest_list, longest_string = _longest_list_and_string(value)
    target_chars = int(max_tokens * chars_per_token)

    # Re-encoding without escapes can shrink a result below the cap on its own
    # (CJK text in \uXXXX form), and the trimmed candidates below would then
    # cut records the complete JSON keeps.
    complete = json.dumps(value, ensure_ascii=False, allow_nan=False)
    if len(complete) <= 4 * target_chars and num_tokens_from_string(complete) <= max_tokens:
        return complete

    def render(max_items: Optional[int], max_chars: int) -> str:
        cuts: set[str] = set()
        text = json.dumps(_shrink_json(value, max_items, max_chars, cuts), ensure_ascii=False, allow_nan=False)
        kept = []
        if "chars" in cuts:
            kept.append(f"strings keep their first {max_chars:,} characters")
        if "items" in cuts:
            kept.append(f"lists keep their first {max_items:,} item{'s' if max_items != 1 else ''}")
        if kept:
            text += (
                f"\n\n[... tool result truncated: {tokens:,} tokens exceeded the {max_tokens:,}-token "
                f"per-result limit; {', '.join(kept)}; each cut is marked in place ...]"
            )
        return text

    # Nothing fits when even the smallest candidate is over the cap; 1,000
    # CJK or emoji characters can take 2,000 tokens, so a lower floor is
    # tried before giving up. The length check skips tokenizing a wide
    # result that has no list or long string to cut.
    for floor in (_JSON_TRIM_MIN_STRING_CHARS, 200):
        smallest = render(0, floor)
        if len(smallest) <= 4 * target_chars and num_tokens_from_string(smallest) <= max_tokens:
            break
        if longest_string <= 200:
            return None  # a lower floor would cut nothing more
    else:
        return None
    every_item = render(None, floor)

    def fit(target_chars: int) -> str:
        if len(every_item) <= target_chars:
            chars = _largest_fitting(floor, max(floor, longest_string), lambda n: len(render(None, n)) <= target_chars)
            return render(None, chars)
        if len(smallest) > target_chars:
            # The estimate is rough (the note packs more characters per
            # token than the result); the token count above decided.
            return smallest
        items = _largest_fitting(0, longest_list, lambda n: len(render(n, floor)) <= target_chars)
        return render(items, floor)

    # Search the size on the token count: the character estimate is off when
    # the result's start and end pack into tokens differently.
    best, best_tokens = smallest, num_tokens_from_string(smallest)
    fits_up_to, fails_from = len(smallest), None
    for _ in range(8):
        text = fit(target_chars)
        text_tokens = num_tokens_from_string(text)
        if text_tokens <= max_tokens:
            if text_tokens > best_tokens:
                best, best_tokens = text, text_tokens
            if text_tokens >= 0.95 * max_tokens:
                break
            fits_up_to = max(fits_up_to, target_chars)
            # The next items may pack more characters per token than these:
            # grow the target even when the ratio says this is the size.
            aim = max(int(len(text) * max_tokens * 0.98 / max(text_tokens, 1)), target_chars * 3 // 2)
        else:
            fails_from = target_chars if fails_from is None else min(fails_from, target_chars)
            aim = int(len(text) * max_tokens * 0.98 / text_tokens)
        if fails_from is not None and not fits_up_to < aim < fails_from:
            aim = (fits_up_to + fails_from) // 2
        if aim <= fits_up_to:
            break
        target_chars = aim
    return best


def _bound_tool_response_for_llm(tool_response: Any, *, max_tokens: Optional[int] = None) -> Any:
    """Cap a single tool result before it enters the LLM message array.

    One uncapped web page / API response has produced multi-hundred-KB tool
    results that get re-sent in every subsequent round of the tool loop —
    blowing conversations past every model's context window (observed in
    prod up to a 14M-token estimated prompt). The durability journal and
    the persisted conversation keep the FULL result (bounded separately at
    persistence); only the copy handed to the model is truncated here.
    """
    from docsgpt.core.settings import settings

    if max_tokens is None:
        max_tokens = int(settings.TOOL_RESULT_MAX_TOKENS or 0)
    if max_tokens <= 0:
        return tool_response
    text, tokens = _measure_tool_response(tool_response)
    if tokens <= max_tokens:
        return tool_response
    return _cut_tool_response(text, tokens, max_tokens, tool_response)


def _measure_tool_response(tool_response: Any) -> tuple[str, int]:
    """``(text, tokens)`` of a tool result as the per-result cap counts it."""
    from docsgpt.utils import num_tokens_from_string

    text = tool_response if isinstance(tool_response, str) else str(tool_response)
    return text, num_tokens_from_string(text)


def _cut_tool_response(
    text: str,
    tokens: int,
    max_tokens: int,
    tool_response: Any = None,
    redact: Optional[Callable[[Any], Any]] = None,
) -> str:
    """``text`` cut to its start and end, with a marker in between.

    A JSON ``tool_response`` is shortened as JSON instead, so the model still
    gets valid JSON with its keys (``_trim_json_for_llm``).
    """
    from docsgpt.utils import num_tokens_from_string

    chars_per_token = len(text) / tokens if tokens > 0 else 4
    if tool_response is not None:
        try:
            trimmed = _trim_json_for_llm(tool_response, tokens, max_tokens, chars_per_token, redact)
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            # The tool already ran: a result this cannot walk (too deep,
            # cyclic) gets the plain cut below rather than failing the call.
            logger.warning("JSON-aware trimming failed; cutting the tool result as text", exc_info=True)
            trimmed = None
        if trimmed is not None:
            logger.warning(
                "JSON tool result trimmed from %s to %s tokens before LLM handoff",
                tokens,
                num_tokens_from_string(trimmed),
            )
            return trimmed
    marker = (
        f"\n\n[... tool result truncated: {tokens:,} tokens exceeded the "
        f"{max_tokens:,}-token per-result limit ...]\n\n"
    )
    # The marker is part of the LLM-visible result, including at very small
    # per-action limits. Count the full candidate rather than relying on a
    # character estimate (which can differ from the actual token count).
    if num_tokens_from_string(marker.strip()) > max_tokens:
        marker = "\n\n[tool result truncated]\n\n"
    if num_tokens_from_string(marker.strip()) > max_tokens:
        return next(
            (fallback for fallback in ("Truncated", "...", "") if num_tokens_from_string(fallback) <= max_tokens),
            "",
        )
    remaining = max(0, max_tokens - num_tokens_from_string(marker))
    keep = min(len(text) // 2, int(remaining * chars_per_token * 0.4))
    while keep > 0:
        candidate = text[:keep] + marker + text[-keep:]
        if num_tokens_from_string(candidate) <= max_tokens:
            logger.warning("Tool result truncated from %s to <=%s tokens before LLM handoff", tokens, max_tokens)
            return candidate
        keep //= 2
    return marker.strip()


def _call_record(executor: Any, call_id: Optional[str]) -> Optional[Dict]:
    """The executor's latest ``tool_calls`` entry for ``call_id``."""
    calls = getattr(executor, "tool_calls", None)
    if not call_id or not isinstance(calls, list):
        return None
    for entry in reversed(calls):
        if isinstance(entry, dict) and entry.get("call_id") == call_id:
            return entry
    return None


def _positive_int(value: Any) -> Optional[int]:
    """``value`` as a positive token count, or ``None`` when it is not one.

    Only a real positive integer counts; ``bool``, floats, and numeric strings are
    rejected rather than coerced, so an invalid action value falls back to the
    global cap instead of silently becoming a different budget.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _action_result_max_tokens(tools_dict: Optional[Dict], executor: Any, llm_name: str) -> Optional[int]:
    """An API action's configured result budget, from ``config["actions"][name]["max_result_tokens"]``.

    The executor maps the LLM-visible name the model called to the tool row and
    its action name; only ``api_tool`` actions carry this setting, since their
    config is user-authored data rather than refreshed tool metadata.

    Args:
        tools_dict: The turn's tools, keyed by tool id.
        executor: The turn's executor, whose ``_name_to_tool`` map resolves the call.
        llm_name: The tool name the model called.

    Returns:
        The action's limit in tokens, or ``None`` for the global cap.
    """
    if not isinstance(tools_dict, dict) or not llm_name:
        return None
    mapping = getattr(executor, "_name_to_tool", None)
    target = mapping.get(llm_name) if isinstance(mapping, dict) else None
    if not isinstance(target, tuple) or len(target) != 2:
        return None
    tool_id, action_name = target
    tool = tools_dict.get(tool_id)
    if not isinstance(tool, dict) or tool.get("name") != "api_tool":
        return None
    actions = (tool.get("config") or {}).get("actions")
    action = actions.get(action_name) if isinstance(actions, dict) else None
    return _positive_int(action.get("max_result_tokens")) if isinstance(action, dict) else None


def bound_tool_result_for_llm(
    agent: Any,
    tools_dict: Optional[Dict],
    call_id: Optional[str],
    tool_response: Any,
    *,
    tool: str = "",
    executor: Any = None,
    record: Optional[Dict] = None,
    final: bool = False,
) -> Any:
    """Cap a tool result for the model, storing one over the cap whole behind a ref when it can still be queried.

    An API action's ``max_result_tokens`` replaces the global cap for that call;
    without one the global cap applies, as before.
    """
    from docsgpt.core.settings import settings

    executor = executor if executor is not None else getattr(agent, "tool_executor", None)
    max_tokens = _action_result_max_tokens(tools_dict, executor, tool) or int(settings.TOOL_RESULT_MAX_TOKENS or 0)
    if max_tokens <= 0:
        return tool_response
    _offer_query_for_job_ref(agent, tools_dict, executor, call_id, tool_response, record)
    text, tokens = _measure_tool_response(tool_response)
    if tokens <= max_tokens:
        return tool_response
    from docsgpt.agents.tool_result_refs import offload_result
    from docsgpt.agents.tools.query_tool_result import QUERY_TOOL_RESULT

    entry = record if record is not None else _call_record(executor, call_id)
    # The query tool pages its own output, so a page is never stored again; a
    # round after which no tool can run, or a turn where the query tool's name
    # is taken, could never read a ref either.
    is_query = (entry or {}).get("tool_name") == QUERY_TOOL_RESULT or tool == QUERY_TOOL_RESULT
    # Past the context limit the turn wraps up with a call that has no tools.
    final = final or getattr(agent, "context_limit_reached", False) is True
    offloaded = None
    if not is_query and not final and query_tool_available(tools_dict, executor):
        held = getattr(executor, "screened_structured", None)
        try:
            offloaded = offload_result(
                tool_response,
                executor=executor,
                tool=tool or str((entry or {}).get("action_name") or ""),
                tokens=tokens,
                text=text,
                max_tokens=max_tokens,
                structured=(lambda: held(call_id)) if callable(held) else None,
            )
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.warning("Storing a large tool result failed; cutting it instead", exc_info=True)
    if offloaded is None:
        return _cut_tool_response(text, tokens, max_tokens, tool_response, _secret_redactor(executor))
    if entry is not None:
        entry["result_ref"] = offloaded.ref
    activate_query_tool(agent, tools_dict, executor)
    logger.info("Tool result of %s tokens stored as %s", tokens, offloaded.ref)
    return offloaded.text


def _secret_redactor(executor: Any) -> Optional[Callable[[Any], Any]]:
    """Redact the secrets the executor filled into a tool's parameters, or ``None`` when it has none to know."""
    exposed = getattr(executor, "exposed_secrets", None)
    filled = getattr(executor, "secret_values", None)
    if not (callable(exposed) or isinstance(filled, dict)):
        return None
    from docsgpt.monitors import secret_refs

    def redact(value: Any) -> Any:
        # Looked up inside the call: a failure falls back to the text cut in the caller.
        secrets = {**(filled if isinstance(filled, dict) else {}), **(exposed() if callable(exposed) else {})}
        return secret_refs.redact(value, secrets)

    return redact


def _offer_query_for_job_ref(
    agent: Any, tools_dict: Optional[Dict], executor: Any, call_id: Optional[str], response: Any, record: Optional[Dict]
) -> None:
    """Make ``query_tool_result`` callable when ``check_job`` shows a job result stored whole behind a ref."""
    from docsgpt.agents.tool_result_refs import is_ref
    from docsgpt.agents.tools.check_job import CHECK_JOB

    ref = response.get("result_ref") if isinstance(response, dict) else None
    entry = record if record is not None else _call_record(executor, call_id)
    if not is_ref(ref) or entry is None or entry.get("tool_name") != CHECK_JOB:
        return
    if query_tool_available(tools_dict, executor) and activate_query_tool(agent, tools_dict, executor):
        # The next turn keeps the tool too (``history_has_refs``).
        entry["result_ref"] = ref


def query_tool_available(tools_dict: Optional[Dict], executor: Any) -> bool:
    """Whether ``query_tool_result`` is, or can be made, callable this turn."""
    from docsgpt.agents.tools.query_tool_result import (
        QUERY_TOOL_RESULT,
        QUERY_TOOL_RESULT_TOOL_ID,
        query_tool_name_free,
    )

    if not isinstance(tools_dict, dict) or executor is None:
        return False
    mapping = getattr(executor, "_name_to_tool", None)
    if isinstance(mapping, dict) and QUERY_TOOL_RESULT in mapping:
        return mapping[QUERY_TOOL_RESULT] == (QUERY_TOOL_RESULT_TOOL_ID, QUERY_TOOL_RESULT)
    return callable(getattr(executor, "append_tools_for_llm", None)) and query_tool_name_free(tools_dict)


def activate_query_tool(agent: Any, tools_dict: Optional[Dict], executor: Any) -> bool:
    """Add ``query_tool_result`` to the turn's tools and the model's tool list once; whether it is callable."""
    from docsgpt.agents.tools.query_tool_result import QUERY_TOOL_RESULT, QUERY_TOOL_RESULT_TOOL_ID

    if not isinstance(tools_dict, dict) or executor is None:
        return False
    mapping = getattr(executor, "_name_to_tool", None)
    if isinstance(mapping, dict) and mapping.get(QUERY_TOOL_RESULT) == (QUERY_TOOL_RESULT_TOOL_ID, QUERY_TOOL_RESULT):
        return True
    from docsgpt.agents.tools.query_tool_result import add_query_tool_result_tool

    if not add_query_tool_result_tool(tools_dict):
        return False
    append = getattr(executor, "append_tools_for_llm", None)
    if not callable(append):
        return False
    schemas = append(tools_dict, [QUERY_TOOL_RESULT_TOOL_ID])
    tools = getattr(agent, "tools", None)
    if schemas and isinstance(tools, list):
        # In place: the turn's tool catalog holds this list (``tool_search``).
        tools.extend(schemas)
    from docsgpt.agents.tool_search import catalog_of

    catalog = catalog_of(executor)
    if catalog is not None and schemas:
        catalog.register(schemas, getattr(executor, "_name_to_tool", None) or {})
    return bool(schemas)


@dataclass
class ToolCall:
    """Represents a tool/function call from the LLM."""

    id: str
    name: str
    arguments: Union[str, Dict]
    index: Optional[int] = None
    thought_signature: Optional[str] = None
    # The answer ended before the call was complete (``mark_cut_off_call``).
    cut_off: bool = False

    @classmethod
    def from_dict(cls, data: Dict) -> "ToolCall":
        """Create ToolCall from dictionary."""
        return cls(
            id=data.get("id", ""),
            name=data.get("name", ""),
            arguments=data.get("arguments", {}),
            index=data.get("index"),
        )


@dataclass
class LLMResponse:
    """Represents a response from the LLM."""

    content: str
    tool_calls: List[ToolCall]
    finish_reason: str
    raw_response: Any
    reasoning_content: str = ""

    @property
    def requires_tool_call(self) -> bool:
        """Check if the response requires tool calls, those of a round the output limit ended included."""
        return bool(self.tool_calls) and self.finish_reason in ("tool_calls", "length")


# Stands in for the current turn's message in what a mid-execution compression
# summarizes: the message (and the files inlined into it) is carried over
# verbatim instead, so the summary never replaces the documents the turn is
# working from.
CURRENT_TURN_STUB = (
    "[The current request and its attached files are kept verbatim after this "
    "summary and are not part of it.]"
)
_CONTINUATION_PROMPT = "Please continue with the remaining tasks based on the context above."


def _is_restated_payload(existing: str, incoming: str) -> bool:
    """True when ``incoming`` restates an already-complete ``existing`` payload.

    Genuine argument deltas are fragments: a strict prefix of a single
    top-level JSON object can never parse, because the outer brace balances
    only at the final character. So "``existing`` parses on its own" is a
    reliable signal that it is finished and ``incoming`` is a restatement
    rather than a continuation.

    The character check runs first and is what keeps this O(1) per frame —
    parsing the accumulator on every delta would be quadratic in the number
    of frames, which is 100 ms+ of CPU for a large artifact spec streamed a
    few characters at a time.
    """
    if not existing or not incoming:
        return False
    if existing.rstrip()[-1:] not in ("}", "]") or incoming.lstrip()[:1] not in ("{", "["):
        return False
    try:
        json.loads(existing)
    except ValueError:
        return False
    return True


def merge_tool_call(tool_calls: Dict[Any, ToolCall], call: ToolCall) -> None:
    """Fold one streamed tool-call chunk into the calls read so far.

    Args:
        tool_calls: The calls so far, keyed by stream index (index-less complete calls get keys of their own).
        call: The chunk's call: a delta of an indexed call, or a complete one.
    """
    if call.index is None:
        # Providers like Google emit each parallel call as
        # a COMPLETE, index-less ToolCall per chunk. They
        # must never be merged into one another (dict
        # arguments would even raise on ``+=``).
        tool_calls[("complete", len(tool_calls))] = call
        return
    if call.index not in tool_calls:
        tool_calls[call.index] = call
    else:
        existing = tool_calls[call.index]
        # Decide BEFORE the id/name overwrite below: a gateway
        # that reuses one index for sequential DISTINCT calls
        # is indistinguishable from a restatement once the
        # identity is gone. Restatement frames carry neither
        # id nor name, so a differing one means a new call.
        is_new_call = bool(
            (call.id and existing.id and call.id != existing.id)
            or (call.name and existing.name and call.name != existing.name)
        )
        if is_new_call:
            logger.warning(
                "tool_call_index_reused_by_distinct_call",
                extra={
                    "index": call.index,
                    "previous_call": f"{existing.id}/{existing.name}",
                    "incoming_call": f"{call.id}/{call.name}",
                    # A visual's page stays out of the logs.
                    "dropped_prefix": "" if SHOW_VISUAL in (existing.name or "") else str(existing.arguments)[:120],
                },
            )
        if call.id:
            existing.id = call.id
        if call.name:
            existing.name = call.name
        if call.arguments:
            if existing.arguments is None:
                existing.arguments = call.arguments
            elif isinstance(existing.arguments, str) and isinstance(
                call.arguments, str
            ):
                if (
                    _is_restated_payload(
                        existing.arguments, call.arguments
                    )
                    and not is_new_call
                ):
                    # Some OpenAI-compatible gateways restate
                    # the WHOLE argument payload on the finish
                    # frame for an index instead of streaming
                    # deltas. Appending produced '{...}{...}',
                    # which never parses, so the tool call
                    # failed on every one of the turn's
                    # MAX_TOOL_ITERATIONS rounds while the turn
                    # still reported status='complete'.
                    existing.arguments = call.arguments
                else:
                    existing.arguments += call.arguments
            else:
                # Complete (non-delta) payloads: latest wins.
                existing.arguments = call.arguments
        # Preserve thought_signature for Google Gemini 3 models
        if call.thought_signature:
            existing.thought_signature = call.thought_signature


def _takes_no_arguments(tools: Optional[List[Dict]], name: str) -> bool:
    """Whether ``tools`` declares the tool ``name`` with no parameters but those the background layer adds."""
    schema = next((tool["function"].get("parameters") for tool in tools or [] if tool["function"]["name"] == name), None)
    properties = schema.get("properties") if isinstance(schema, dict) else None
    return isinstance(properties, dict) and not set(properties).difference(CONTROL_ARGS)


def mark_cut_off_call(calls: List[ToolCall], tools: Optional[List[Dict]]) -> bool:
    """Mark the unfinished call of a round that was cut off, when it has one.

    A model writes its calls in order, so only the last can be unfinished:
    its arguments do not parse, or none arrived for a tool that has some. A
    provider that sends calls whole gives a dict. What did arrive is dropped,
    so half a call is never run, shown or sent back.

    Args:
        calls: The round's calls, in order; the last is changed in place.
        tools: The tool schemas the round was offered.

    Returns:
        True when a call was marked.
    """
    last = calls[-1] if calls else None
    if last is None or isinstance(last.arguments, dict):
        return False
    arrived = (last.arguments or "").strip()
    whole = _parsed_arguments(arrived) is not None if arrived else _takes_no_arguments(tools, last.name)
    if whole:
        return False
    last.cut_off = True
    last.arguments = "{}"
    logger.warning("tool call %s was cut off before it was complete; not run", last.name)
    return True


def record_cut_off_call(agent: Any, tools_dict: Optional[Dict], call: ToolCall, result: str) -> Dict[str, Any]:
    """Keep a cut-off call on the message, in the journal and in the trace, as a failed one.

    Args:
        agent: The agent running the turn.
        tools_dict: The turn's tools.
        call: The cut-off call, its id set.
        result: What the model was told about it.

    Returns:
        The recorded entry.
    """
    data = record_refused_call(
        agent.tool_executor,
        {
            "call_id": call.id,
            "tool_name": LLMHandler._tool_name_of(agent, tools_dict, call) or "unknown",
            "action_name": call.name,
            "error_type": "output_limit",
        },
        reason=_CUT_OFF_REASON,
        model_text=result,
        journal_error=result,
    )
    trace_unexecuted_tool_call(call, data)
    return data


def collect_stream(
    chunks: Iterable[Any],
    parse: Callable[[Any], LLMResponse],
    finished: Callable[[], bool] = lambda: False,
) -> LLMResponse:
    """Read a whole ``gen_stream`` into one answer: its text, tool calls and reasoning.

    For a caller that needs the answer a non-streaming call returns but
    streams anyway, so the connection carries data while the model writes
    (a proxy cuts a request that stays silent for minutes). A failure once
    the answer is complete (a trailing usage frame or ``[DONE]``) keeps the
    answer, as :meth:`LLMHandler.handle_streaming` does. A content refusal is
    raised even then: the provider cut the answer off.

    Args:
        chunks: The stream: text strings, ``{"type": "thought"}`` dicts and provider chunks.
        parse: Parses a provider chunk (the handler of the provider that answered).
        finished: True once the provider sent its finish signal (``_stream_reached_finish``).

    Returns:
        The answer, with ``finish_reason`` ``tool_calls`` when the model called tools.
    """
    content: List[str] = []
    reasoning: List[str] = []
    tool_calls: Dict[Any, ToolCall] = {}
    finish_reason = None
    iterator = iter(chunks)
    try:
        while True:
            try:
                chunk = next(iterator)
            except StopIteration:
                break
            except Exception as exc:
                if is_budget_exhausted(exc) or _is_content_refusal(exc, chained=False):
                    raise
                if finish_reason is None and not finished():
                    raise
                logger.warning("Provider stream failed after finish; keeping the answer", exc_info=True)
                break
            if isinstance(chunk, dict) and chunk.get("type") == "thought":
                reasoning.append(chunk.get("thought") or "")
                continue
            if isinstance(chunk, str):
                content.append(chunk)
                continue
            parsed = parse(chunk)
            if parsed.reasoning_content:
                reasoning.append(parsed.reasoning_content)
            for call in parsed.tool_calls or []:
                merge_tool_call(tool_calls, call)
            if parsed.content:
                content.append(parsed.content)
            if parsed.finish_reason == "tool_calls":
                finish_reason = "tool_calls"
    finally:
        close = getattr(iterator, "close", None)
        if callable(close):
            close()
    return LLMResponse(
        content="".join(content),
        tool_calls=list(tool_calls.values()),
        finish_reason=finish_reason or ("tool_calls" if tool_calls else "stop"),
        raw_response=None,
        reasoning_content="".join(reasoning),
    )


def _caller_limits_output(agent: Any) -> bool:
    """Whether the caller set the output limit of the turn (``llm_params``)."""
    params = getattr(agent, "llm_params", None)
    return isinstance(params, dict) and bool(params.get("max_tokens") or params.get("max_completion_tokens"))


def output_request(agent: Any, tools: Optional[List[Dict]]) -> Dict[str, int]:
    """The gen kwargs that ask for the output room the offered ``tools`` need (``Tool.output_tokens``).

    A limit the caller set (``llm_params``) stands, so nothing is asked beside
    it. The model's own limit is applied where the wish is mapped
    (``BaseLLM.output_token_limit``).

    Args:
        agent: The agent about to call its model.
        tools: The tool schemas the call sends.

    Returns:
        The kwargs to add to the call; empty when no offered tool asks for room.
    """
    needs = getattr(getattr(agent, "tool_executor", None), "output_tokens", None)
    if not tools or not isinstance(needs, dict) or not needs:
        return {}
    if _caller_limits_output(agent):
        return {}
    wanted = max(needs.get(tool["function"]["name"], 0) for tool in tools)
    return {OUTPUT_TOKENS_WANTED: wanted} if wanted else {}


def _calls_started(agent: Any, calls: Iterable[Tuple[int, str]], started: Set[int]) -> Generator:
    """Tell the client, once each, of the calls the model has begun to a tool that wants it (``Tool.announces_start``).

    Args:
        agent: The agent whose turn it is.
        calls: The calls begun so far, as their place in the round and the name the model called.
        started: The places told of already; the new ones are added.

    Yields:
        A ``tool_call_started`` event a call. It has nothing of the call's arguments.
    """
    announced = getattr(getattr(agent, "tool_executor", None), "announced_tools", None)
    if not isinstance(announced, dict):
        return
    for position, name in calls:
        if name in announced and position not in started:
            started.add(position)
            yield {"type": "tool_call_started", "data": {"tool_name": announced[name], "action_name": name}}


def take_tool_images(executor: Any, message: Dict) -> Dict:
    """Move the images the last tool call queued onto its tool message.

    Args:
        executor: The executor whose ``pending_native_parts`` holds them.
        message: The call's tool message; edited in place.

    Returns:
        ``message``.
    """
    from docsgpt.llm.tool_images import IMAGES_KEY

    refs = getattr(executor, "pending_native_parts", None)
    if isinstance(refs, list) and refs:
        executor.pending_native_parts = []
        message[IMAGES_KEY] = refs
    return message


class LLMHandler(ABC):
    """Abstract base class for LLM handlers."""

    def __init__(self):
        self.llm_calls = []
        self.tool_calls = []
        # The turn's loop state (loop detector, clock, earlier results); reset when a turn starts.
        self._start_turn()
        # Cache of provider-name -> handler used by ``_parse_for_response``
        # to parse chunks from a model that a cross-provider fallback
        # swapped in underneath this handler.
        self._parser_by_provider = {}

    def _start_turn(self) -> None:
        """Reset the state one turn's tool loop keeps.

        The turn deadline counts from here: the start of the tool loop, when
        the turn's first model response is read (or the resumed turn's, after
        an approval or a client tool result).
        """
        self._tool_loop = ToolLoopDetector()
        self._turn_started_at = _now()
        # Set once the turn's answer is forced (round cap, deadline, context
        # limit, loop, content filter): every later call of the turn has no tools.
        self._tools_closed = False
        # Repeats answered with a stored result's ref while tools remained: ``(tool message, call, the whole
        # result, action budget)``, cut when the tools close (``_cut_replayed_refs``): no call could read the ref then.
        self._replayed_refs: List[tuple] = []
        # Results of stable tools (``_STABLE_RESULT_TOOLS``) by call, as the model saw them.
        self._stable_results: Dict[str, Dict[str, Any]] = {}
        # Ids of the tool messages the last round added (withheld on a content refusal).
        self._round_tool_call_ids: frozenset = frozenset()
        self._content_filter_handled = False
        # A call of this turn was cut off; a second one closes the tools.
        self._call_cut_off = False

    @staticmethod
    def _start_search_budget(agent: Any) -> None:
        """Set the turn's search limit on the executor, which counts the model's and its scripts' searches.

        The count itself stays: a resumed turn's executor starts from the
        searches the turn ran before its pause.
        """
        executor = getattr(agent, "tool_executor", None)
        if executor is None:
            return
        executor.search_call_limit = _max_search_calls(agent)
        executor.search_limit_hit = False

    @staticmethod
    def _search_limit_hit(agent: Any) -> bool:
        """Whether a search of this turn was refused past the search limit (``take_search_call``)."""
        return getattr(getattr(agent, "tool_executor", None), "search_limit_hit", False) is True

    def _deadline_passed(self, agent: Any) -> bool:
        """Whether the turn's deadline (``_turn_deadline_seconds``) has passed."""
        limit = _turn_deadline_seconds(agent)
        started = getattr(self, "_turn_started_at", None)
        if limit <= 0 or started is None:
            return False
        return _now() - started >= limit

    @staticmethod
    def _new_tool_call_ids(before: List[Dict], after: List[Dict]) -> frozenset:
        """Ids of the tool messages in ``after`` that ``before`` did not hold."""
        known = {id(m) for m in before}
        return frozenset(
            m.get("tool_call_id")
            for m in after
            if isinstance(m, dict) and m.get("role") == "tool" and id(m) not in known and m.get("tool_call_id")
        )

    def _withhold_refused_round(self, exc: BaseException, messages: List[Dict]) -> Optional[List[Dict]]:
        """The messages with the last round's tool results withheld, when the provider refused them.

        Once per turn, for a content refusal of the call that follows a tool
        round: each of that round's tool messages keeps its place (so every
        call stays answered) with its content replaced by a statement, and a
        note closes the tool phase. The caller makes one final call without
        tools.

        Args:
            exc: The error the model call raised.
            messages: The messages that call sent.

        Returns:
            The new messages, or None when the error is not handled here.
        """
        ids = getattr(self, "_round_tool_call_ids", None)
        if getattr(self, "_content_filter_handled", False) or not ids or is_budget_exhausted(exc):
            return None
        if not _is_content_refusal(exc):
            return None
        from docsgpt.llm.tool_images import IMAGES_KEY

        withheld = 0
        rebuilt: List[Dict] = []
        for message in messages:
            if isinstance(message, dict) and message.get("role") == "tool" and message.get("tool_call_id") in ids:
                message = {k: v for k, v in message.items() if k != IMAGES_KEY}
                message["content"] = _WITHHELD_RESULT
                withheld += 1
            rebuilt.append(message)
        if not withheld:
            return None
        if rebuilt and rebuilt[-1].get("role") == "user" and rebuilt[-1].get("content") in _TRAILING_NOTES:
            rebuilt.pop()
        rebuilt.append({"role": "user", "content": _CONTENT_FILTER_NOTE})
        self._content_filter_handled = True
        self._tools_closed = True
        logger.warning(
            "model provider's content filter refused the request after a tool round; "
            "withholding %d tool result(s) and answering without tools (%s)",
            withheld,
            type(exc).__name__,
        )
        return rebuilt

    @staticmethod
    def _tool_name_of(agent: Any, tools_dict: Optional[Dict], call: "ToolCall") -> Optional[str]:
        """The name of the tool a call resolves to (``internal_search``, ``memory``, ...), or None."""
        mapping = getattr(getattr(agent, "tool_executor", None), "_name_to_tool", None)
        if not isinstance(mapping, dict) or not isinstance(tools_dict, dict) or not call.name:
            return None
        resolved = mapping.get(call.name)
        if not isinstance(resolved, tuple) or not resolved:
            return None
        entry = tools_dict.get(resolved[0])
        name = entry.get("name") if isinstance(entry, dict) else None
        return name if isinstance(name, str) else None

    @classmethod
    def _stable_result_key(cls, agent: Any, tools_dict: Optional[Dict], call: "ToolCall") -> Optional[str]:
        """The key of a call whose result is stable within the turn, or None for any other call.

        Args:
            agent: The agent running the turn.
            tools_dict: The turn's tools.
            call: The tool call.

        Returns:
            The call's name and canonical arguments as JSON, or None when the
            tool is not in ``_STABLE_RESULT_TOOLS`` or its arguments do not parse.
        """
        if cls._tool_name_of(agent, tools_dict, call) not in _STABLE_RESULT_TOOLS:
            return None
        args = _parsed_arguments(call.arguments)
        if args is None:
            return None
        try:
            return json.dumps([call.name, args], sort_keys=True, default=str)
        except (TypeError, ValueError):
            return None

    @abstractmethod
    def parse_response(self, response: Any) -> LLMResponse:
        """Parse raw LLM response into standardized format."""
        pass

    def _parse_for_response(self, agent, response: Any) -> "LLMResponse":
        """Parse ``response`` with the handler matching the model that
        actually produced it.

        ``BaseLLM`` runs model fallback *below* the agent (see
        ``BaseLLM._stream_with_fallback``): a Google-primary agent that is
        rate-limited can fail over to an OpenAI-compatible backup inside the
        same ``gen_stream`` call. This handler was built for the primary
        provider, so its ``parse_response`` cannot read the backup's chunk
        shape and silently drops tool calls — the agent then stops after the
        first text instead of running the tool loop.

        ``parse_response`` is the only provider-specific step that matters
        here: both providers' ``_iterate_stream`` and ``create_tool_message``
        are identical, so only this call is routed. The orchestration state
        (buffers, ``tool_calls``, ``llm_calls``) stays on ``self``.
        """
        provider = getattr(getattr(agent, "llm", None), "_responding_provider", None)
        if not isinstance(provider, str):
            return self.parse_response(response)
        return self._handler_for_provider(provider).parse_response(response)

    def _handler_for_provider(self, provider: str) -> "LLMHandler":
        """Resolve (and cache) the handler for ``provider``. Reuses ``self``
        when it already matches that provider, so the common no-fallback path
        is unchanged."""
        cached = self._parser_by_provider.get(provider)
        if cached is not None:
            return cached
        from docsgpt.llm.handlers.handler_creator import LLMHandlerCreator

        handler = LLMHandlerCreator.create_handler(provider)
        if type(handler) is type(self):
            handler = self
        self._parser_by_provider[provider] = handler
        return handler

    @abstractmethod
    def create_tool_message(self, tool_call: ToolCall, result: Any) -> Dict:
        """Create a tool result message for the conversation history."""
        pass

    @abstractmethod
    def _iterate_stream(self, response: Any) -> Generator:
        """Iterate through streaming response chunks."""
        pass

    def process_message_flow(
        self,
        agent,
        initial_response,
        tools_dict: Dict,
        messages: List[Dict],
        attachments: Optional[List] = None,
        stream: bool = False,
    ) -> Union[str, Generator]:
        """
        Main orchestration method for processing LLM message flow.

        Args:
            agent: The agent instance
            initial_response: Initial LLM response
            tools_dict: Dictionary of available tools
            messages: Conversation history
            attachments: Optional attachments
            stream: Whether to use streaming

        Returns:
            Final response or generator for streaming
        """
        messages = self.prepare_messages(agent, messages, attachments)

        if stream:
            return self.handle_streaming(agent, initial_response, tools_dict, messages)
        else:
            return self.handle_non_streaming(
                agent, initial_response, tools_dict, messages
            )

    def prepare_messages(
        self, agent, messages: List[Dict], attachments: Optional[List] = None
    ) -> List[Dict]:
        """
        Prepare messages with attachments and provider-specific formatting.


        Args:
            agent: The agent instance
            messages: Original messages
            attachments: List of attachments

        Returns:
            Prepared messages list
        """
        plan = self._attachment_plan_of(agent)
        if plan is not None:
            return self._prepare_planned_messages(agent, messages, plan)
        if getattr(agent, "_attachments_merged", False) is True:
            # A resumed turn: its saved messages already carry the files.
            return messages
        if not attachments:
            return messages
        logger.info(f"Preparing messages with {len(attachments)} attachments")
        supported_types = agent.llm.get_supported_attachment_types()

        # Check if provider supports images but not PDF (synthetic PDF support)
        supports_images = any(t.startswith("image/") for t in supported_types)
        supports_pdf = "application/pdf" in supported_types

        # Process attachments, converting PDFs to images if needed
        processed_attachments = []
        for attachment in attachments:
            mime_type = attachment.get("mime_type")

            # Synthetic PDF support: convert PDF to images if LLM supports images but not PDF
            if mime_type == "application/pdf" and supports_images and not supports_pdf:
                logger.info(
                    f"Converting PDF to images for synthetic PDF support: {attachment.get('path', 'unknown')}"
                )
                try:
                    from docsgpt.agents.attachment_budget import SYNTHETIC_PDF_MAX_PAGES

                    # The renderer returns one page past the cap as a signal.
                    converted_images = self._convert_pdf_to_images(attachment)[:SYNTHETIC_PDF_MAX_PAGES]
                    processed_attachments.extend(converted_images)
                    logger.info(
                        f"Converted PDF to {len(converted_images)} images"
                    )
                except Exception as e:
                    if is_budget_exhausted(e):
                        raise
                    logger.error(
                        f"Failed to convert PDF to images, falling back to text: {e}"
                    )
                    # Fall back to treating as unsupported (text extraction)
                    processed_attachments.append(attachment)
            else:
                processed_attachments.append(attachment)

        supported_attachments = [
            a for a in processed_attachments if a.get("mime_type") in supported_types
        ]
        unsupported_attachments = [
            a for a in processed_attachments if a.get("mime_type") not in supported_types
        ]

        # Process supported attachments with the LLM's custom method

        if supported_attachments:
            logger.info(
                f"Processing {len(supported_attachments)} supported attachments"
            )
            messages = agent.llm.prepare_messages_with_attachments(
                messages, supported_attachments
            )
        # Process unsupported attachments with default method

        if unsupported_attachments:
            logger.info(
                f"Processing {len(unsupported_attachments)} unsupported attachments"
            )
            messages = self._append_unsupported_attachments(
                messages, unsupported_attachments
            )
        return messages

    @staticmethod
    def _attachment_plan_of(agent) -> Optional[Any]:
        """The agent's attachment plan, when it made one this turn."""
        from docsgpt.agents.attachment_budget import AttachmentPlan

        plan = getattr(agent, "attachment_plan", None)
        return plan if isinstance(plan, AttachmentPlan) else None

    @staticmethod
    def _turn_message(agent, messages: List[Dict]) -> Optional[Dict]:
        """The message this turn's attachments belong to.

        The one ``_build_messages`` built, when it is in ``messages``; else
        the last user message.
        """
        carrier = getattr(agent, "_current_turn_message", None)
        if isinstance(carrier, dict) and any(m is carrier for m in messages):
            return carrier
        for message in reversed(messages):
            if message.get("role") == "user":
                return message
        return None

    def _prepare_planned_messages(self, agent, messages: List[Dict], plan) -> List[Dict]:
        """Merge an attachment plan into the turn's message.

        Native parts go through the provider (images, PDFs, or page images on
        a vision model without PDF support); the plan's text — inlined files
        fenced as untrusted data, partial markers and notes — is placed before
        the user's own words. The turn's message dict is edited in place: the
        provider stream for the first call was created before this runs and
        holds that same dict.

        Args:
            agent: The agent that made the plan.
            messages: The turn's messages.
            plan: The agent's ``AttachmentPlan``.

        Returns:
            The prepared messages.
        """
        if getattr(agent, "_attachments_merged", False):
            return messages
        carrier = self._turn_message(agent, messages)
        if carrier is None:
            return messages

        # The turn's message as the user sent it, so a fallback model can
        # get the files re-planned for its own window.
        agent._turn_content_before_merge = copy.deepcopy(carrier.get("content"))
        prepared, carrier, native_estimate = self.merge_attachment_plan(agent.llm, messages, carrier, plan)
        note = getattr(agent, "note_attachments_merged", None)
        if callable(note):
            note(carrier, native_estimate=native_estimate)
        return prepared

    def merge_attachment_plan(self, llm, messages: List[Dict], carrier: Dict, plan) -> tuple:
        """Put a plan's native parts and text into ``carrier``, in place.

        Args:
            llm: The LLM whose provider formats the native parts.
            messages: Messages ending with (or containing) ``carrier``.
            carrier: The message the plan's files belong to.
            plan: The ``AttachmentPlan`` to merge. A native file that fails to
                convert is switched to its text on the plan.

        Returns:
            The prepared messages, the merged carrier, and what the token
            counter charges for the native parts the merge added.
        """
        from docsgpt.agents.attachment_budget import SYNTHETIC_PDF_MAX_PAGES, FileStatus
        from docsgpt.agents.attachment_context import render_attachment_block

        natives = []
        for planned in plan.files:
            if not (planned.native and planned.status in (FileStatus.INLINE, FileStatus.PARTIAL)):
                continue
            attachment = planned.attachment
            if attachment.get("mime_type") == "application/pdf" and plan.capabilities.synthetic_pdf:
                try:
                    pages = self._convert_pdf_to_images(attachment)
                except Exception as e:
                    if is_budget_exhausted(e):
                        raise
                    logger.error(
                        "Failed to convert PDF %s to images, sending its text: %s",
                        planned.ref,
                        bounded_error_text(e),
                    )
                    self._use_text_instead(planned)
                    continue
                if len(pages) > SYNTHETIC_PDF_MAX_PAGES:
                    # The PDF runs past the page images a turn gets (its page
                    # count was unknown when planned). Never drop the rest
                    # silently: send its text, or mark the pages as partial.
                    if self._has_text(planned):
                        self._use_text_instead(planned)
                        continue
                    pages = pages[:SYNTHETIC_PDF_MAX_PAGES]
                    planned.status = FileStatus.PARTIAL
                    planned.shown_pages = len(pages)
                    planned.native_parts = len(pages)
                natives.extend(pages)
                continue
            natives.append(attachment)

        before = self._native_part_estimate(carrier)
        prepared = messages
        if natives:
            logger.info(f"Sending {len(natives)} planned attachment(s) natively")
            prepared = llm.prepare_messages_with_attachments(messages, natives)
            if not any(message is carrier for message in prepared):
                for message in reversed(prepared):
                    if message.get("role") == "user":
                        carrier = message
                        break

        block = render_attachment_block(plan)
        if block:
            content = carrier.get("content")
            if getattr(getattr(llm, "capabilities", None), "prompt_cache_breakpoints", False) is True:
                # The history replays the question without the files, so it
                # goes first and alone in its text part: the prompt-cache
                # breakpoint on it then marks a prefix later turns resend
                # byte for byte (``OpenAILLM._with_cache_breakpoints``).
                parts = content if isinstance(content, list) else (
                    [{"type": "text", "text": content}] if isinstance(content, str) and content else []
                )
                lead = 0
                while lead < len(parts) and isinstance(parts[lead], dict) and parts[lead].get("type") == "text":
                    lead += 1
                carrier["content"] = [*parts[:lead], {"type": "text", "text": block}, *parts[lead:]]
            elif isinstance(content, list):
                carrier["content"] = [{"type": "text", "text": block}, *content]
            else:
                text = content if isinstance(content, str) else ""
                carrier["content"] = f"{block}\n\n{text}" if text else block

        return prepared, carrier, self._native_part_estimate(carrier) - before

    @staticmethod
    def _has_text(planned) -> bool:
        """Whether a plan entry has stored text to send instead of page images."""
        return bool(str(planned.attachment.get("content") or "").strip()) and planned.text_tokens > 0

    @staticmethod
    def _use_text_instead(planned) -> None:
        """Switch a PDF whose page images could not be made to its extracted text.

        The text is charged for what it is, within what the plan budgeted
        for the page images: a text longer than that is sent as a partial
        head with its marker. With no text the file is unreadable.

        Args:
            planned: The plan entry; edited in place.
        """
        from docsgpt.agents.attachment_budget import (
            MIN_PARTIAL_TOKENS,
            PARTIAL_MARKER_TOKENS,
            PER_FILE_OVERHEAD_TOKENS,
            FileStatus,
        )

        budgeted = planned.inline_tokens
        planned.native = False
        planned.native_parts = 0
        planned.shown_pages = 0
        has_text = LLMHandler._has_text(planned)
        whole = planned.text_tokens + PER_FILE_OVERHEAD_TOKENS
        head = budgeted - PER_FILE_OVERHEAD_TOKENS - PARTIAL_MARKER_TOKENS
        if has_text and whole <= budgeted:
            planned.status = FileStatus.INLINE
            planned.shown_tokens = planned.text_tokens
            planned.inline_tokens = whole
        elif has_text and head >= min(MIN_PARTIAL_TOKENS, planned.text_tokens):
            planned.status = FileStatus.PARTIAL
            planned.shown_tokens = head
            planned.inline_tokens = budgeted
        else:
            planned.status = FileStatus.UNREADABLE
            planned.shown_tokens = 0
            planned.inline_tokens = 0
            planned.reason = "conversion_failed"
            return
        planned.reason = None

    @staticmethod
    def _native_part_estimate(message: Dict) -> int:
        """What the token counter charges for a message's non-text parts."""
        from docsgpt.api.answer.services.compression.token_counter import TokenCounter

        content = message.get("content")
        if not isinstance(content, list):
            return 0
        parts = [p for p in content if isinstance(p, dict) and p.get("type") != "text"]
        return TokenCounter.count_message_tokens([{"content": parts}]) if parts else 0

    def _convert_pdf_to_images(self, attachment: Dict) -> List[Dict]:
        """
        Convert a PDF attachment to a list of image attachments.

        This enables synthetic PDF support for LLMs that support images but not PDFs.

        Args:
            attachment: PDF attachment dictionary with 'path' and optional 'content'

        Returns:
            List of image attachment dictionaries with 'data', 'mime_type', and 'page':
            at most one more than ``SYNTHETIC_PDF_MAX_PAGES``, the extra page
            only saying the PDF is longer.
        """
        from docsgpt.utils import convert_pdf_to_images
        from docsgpt.storage.storage_creator import StorageCreator

        file_path = attachment.get("path")
        if not file_path:
            raise ValueError("No file path provided in PDF attachment")

        storage = StorageCreator.get_storage()

        from docsgpt.agents.attachment_budget import SYNTHETIC_PDF_MAX_PAGES

        # One page past the cap, so a caller can tell a PDF that runs on
        # from one that ends exactly at the cap.
        images_data = convert_pdf_to_images(
            file_path=file_path,
            storage=storage,
            max_pages=SYNTHETIC_PDF_MAX_PAGES + 1,
            dpi=150,
        )

        return images_data

    @staticmethod
    def _is_unreadable_visual(attachment: Dict) -> bool:
        """Whether an unsupported attachment is an image or PDF with no text to use.

        Images and scanned PDFs (``extraction.status == "no_text"``) reach this
        path only on a model that takes neither format natively. They carry no
        text, so dropping them would let the model answer as if nothing had
        been attached.
        """
        mime_type = attachment.get("mime_type") or ""
        if not (mime_type.startswith("image/") or mime_type == "application/pdf"):
            return False
        extraction = (attachment.get("metadata") or {}).get("extraction") or {}
        status = extraction.get("status")
        if status == "no_text":
            return True
        content = attachment.get("content")
        return status in (None, "ok") and content is not None and not str(content).strip()

    def _append_unsupported_attachments(
        self, messages: List[Dict], attachments: List[Dict]
    ) -> List[Dict]:
        """
        Default method to append unsupported attachment content to system prompt.

        Args:
            messages: Current messages
            attachments: List of unsupported attachments

        Returns:
            Updated messages list
        """
        prepared_messages = messages.copy()
        attachment_texts = []
        unreadable_names = []

        for attachment in attachments:
            if self._is_unreadable_visual(attachment):
                unreadable_names.append(attachment.get("filename") or "an attached file")
                continue
            # ``metadata.extraction`` records what parsing actually did.
            # Rows predating it have no ``extraction`` key and pass; rows
            # whose extraction failed must not reach the prompt (a PG row
            # always has a ``content`` key, so key membership is no gate).
            extraction = (attachment.get("metadata") or {}).get("extraction") or {}
            status = extraction.get("status")
            if status is not None and status != "ok":
                logger.info(
                    f"Skipping attachment {attachment.get('id')}: extraction status {status}"
                )
                continue
            content = attachment.get("content")
            if content is None:
                logger.info(
                    f"Skipping attachment {attachment.get('id')}: no extracted content"
                )
                continue
            logger.info(f"Adding attachment {attachment.get('id')} to context")
            note = ""
            if extraction.get("truncated"):
                stored = extraction.get("stored_tokens")
                original = extraction.get("original_tokens")
                counts = (
                    f"only the first {stored:,} of ~{original:,} tokens are included"
                    if isinstance(stored, int) and isinstance(original, int)
                    else "part of the document is missing"
                )
                name = attachment.get("filename") or "This file"
                note = (
                    f'[NOTE: "{name}" was truncated during extraction — {counts}. '
                    "Scope any whole-document claims to this portion.]\n\n"
                )
            attachment_texts.append(f"Attached file content:\n\n{note}{content}")
        if unreadable_names:
            listed = ", ".join(f'"{name}"' for name in unreadable_names)
            attachment_texts.append(
                f"[NOTE: The user attached {listed}, but the current model cannot read "
                "images or scanned PDFs, so the file contents are not available to you. "
                "Tell the user you cannot see the file and suggest switching to a model "
                "that supports images or PDFs. Do not guess what it contains.]"
            )
        if attachment_texts:
            combined_text = "\n\n".join(attachment_texts)

            system_msg = next(
                (msg for msg in prepared_messages if msg.get("role") == "system"),
                {"role": "system", "content": ""},
            )

            if system_msg not in prepared_messages:
                prepared_messages.insert(0, system_msg)
            system_msg["content"] += f"\n\n{combined_text}"
        return prepared_messages

    def _extract_text_from_content(self, content: Any) -> str:
        """
        Convert message content (str or list of parts) to plain text for compression.
        """
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts_text = []
            for item in content:
                if isinstance(item, dict):
                    if "text" in item and item["text"] is not None:
                        parts_text.append(str(item["text"]))
                    elif "function_call" in item or "function_response" in item:
                        # Keep serialized function calls/responses so the compressor sees actions
                        parts_text.append(str(item))
                    elif "files" in item:
                        # Image attachments arrive with raw bytes / base64
                        # inline (see GoogleLLM.prepare_messages_with_attachments).
                        # ``str(item)`` would dump the whole byte/base64
                        # blob into the compression prompt and bust the
                        # compression LLM's input limit.
                        files = item.get("files") or []
                        descriptors = []
                        if isinstance(files, list):
                            for f in files:
                                if isinstance(f, dict):
                                    descriptors.append(
                                        f.get("mime_type") or "file"
                                    )
                                elif isinstance(f, str):
                                    descriptors.append(f)
                        if not descriptors:
                            descriptors = ["file"]
                        parts_text.append(
                            f"[attachment: {', '.join(descriptors)}]"
                        )
            return "\n".join(parts_text)
        return ""

    def _build_conversation_from_messages(self, messages: List[Dict]) -> Optional[Dict]:
        """
        Build a conversation-like dict from current messages so we can compress
        even when the conversation isn't persisted yet. Includes tool calls/results.
        """
        queries = []
        current_prompt = None
        current_tool_calls = {}

        def _commit_query(response_text: str):
            nonlocal current_prompt, current_tool_calls
            if current_prompt is None and not response_text:
                return
            tool_calls_list = list(current_tool_calls.values())
            queries.append(
                {
                    "prompt": current_prompt or "",
                    "response": response_text,
                    "tool_calls": tool_calls_list,
                }
            )
            current_prompt = None
            current_tool_calls = {}

        for message in messages:
            role = message.get("role")
            content = message.get("content")

            if role == "user":
                from docsgpt.agents.attachment_context import strip_attachment_blocks

                current_prompt = strip_attachment_blocks(
                    self._extract_text_from_content(content)
                )

            elif role in {"assistant", "model"}:
                # Standard format: tool_calls array on assistant message
                msg_tool_calls = message.get("tool_calls")
                if msg_tool_calls:
                    for tc in msg_tool_calls:
                        call_id = tc.get("id") or str(uuid.uuid4())
                        func = tc.get("function", {})
                        args = func.get("arguments")
                        if isinstance(args, str):
                            try:
                                args = json.loads(args)
                            except (json.JSONDecodeError, TypeError):
                                pass
                        current_tool_calls[call_id] = {
                            "tool_name": "unknown_tool",
                            "action_name": func.get("name"),
                            "arguments": args,
                            "result": None,
                            "status": "called",
                            "call_id": call_id,
                        }
                    continue

                # Legacy format: function_call/function_response in content list
                if isinstance(content, list):
                    has_fc = False
                    for item in content:
                        if "function_call" in item:
                            has_fc = True
                            fc = item["function_call"]
                            call_id = fc.get("call_id") or str(uuid.uuid4())
                            current_tool_calls[call_id] = {
                                "tool_name": "unknown_tool",
                                "action_name": fc.get("name"),
                                "arguments": fc.get("args"),
                                "result": None,
                                "status": "called",
                                "call_id": call_id,
                            }
                    if has_fc:
                        continue

                response_text = self._extract_text_from_content(content)
                _commit_query(response_text)

            elif role == "tool":
                # Standard format: tool_call_id on tool message
                call_id = message.get("tool_call_id")
                tool_text = self._extract_text_from_content(content)

                if call_id and call_id in current_tool_calls:
                    current_tool_calls[call_id]["result"] = tool_text
                    current_tool_calls[call_id]["status"] = "completed"
                # Legacy: function_response in content list
                elif isinstance(content, list):
                    for item in content:
                        if "function_response" in item:
                            legacy_id = item["function_response"].get("call_id")
                            if legacy_id and legacy_id in current_tool_calls:
                                current_tool_calls[legacy_id]["result"] = tool_text
                                current_tool_calls[legacy_id]["status"] = "completed"
                                break
                elif call_id is None and queries:
                    queries[-1].setdefault("tool_calls", []).append(
                        {
                            "tool_name": "unknown_tool",
                            "action_name": "unknown_action",
                            "arguments": {},
                            "result": tool_text,
                            "status": "completed",
                        }
                    )

        # If there's an unfinished prompt with tool_calls but no response yet, commit it
        if current_prompt is not None or current_tool_calls:
            _commit_query(response_text="")

        if not queries:
            return None

        return {
            "queries": queries,
            "compression_metadata": {
                "is_compressed": False,
                "compression_points": [],
            },
        }

    @staticmethod
    def _current_turn_index(agent, messages: List[Dict]) -> Optional[int]:
        """Position of the current turn's user message in ``messages``.

        The message ``_build_messages`` built, when it is still there. A
        resumed turn's messages were serialized, so the object is gone: the
        turn then starts at the last user message that follows the system
        prompt or a finished answer. Messages the loop adds later (a tool
        result, the wrap-up instruction) follow tool messages instead.
        """
        carrier = getattr(agent, "_current_turn_message", None)
        if isinstance(carrier, dict):
            for index, message in enumerate(messages):
                if message is carrier:
                    return index
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if message.get("role") != "user":
                continue
            previous = messages[index - 1] if index > 0 else None
            if previous is None or previous.get("role") == "system":
                return index
            if (
                previous.get("role") in ("assistant", "model")
                and not previous.get("tool_calls")
                and isinstance(previous.get("content"), str)
            ):
                return index
        return None

    def _split_current_turn(
        self, agent, messages: List[Dict]
    ) -> tuple[List[Dict], Optional[Dict]]:
        """Separate the current turn's message from what may be summarized.

        Returns:
            ``(summarizable, turn)``: ``messages`` with the turn's message
            replaced by :data:`CURRENT_TURN_STUB` (its tool rounds stay, so
            the work done so far is summarized), and the turn's message, or
            None when it cannot be found.
        """
        index = self._current_turn_index(agent, messages)
        if index is None:
            return messages, None
        turn = messages[index]
        stub = {"role": "user", "content": CURRENT_TURN_STUB}
        return [*messages[:index], stub, *messages[index + 1:]], turn

    @staticmethod
    def _in_flight_message_id(agent) -> Optional[str]:
        """The id of the row this turn's answer will be written to, when reserved."""
        message_id = getattr(getattr(agent, "tool_executor", None), "message_id", None)
        return str(message_id) if isinstance(message_id, str) and message_id else None

    @staticmethod
    def _is_in_flight_row(query: Any, in_flight_id: Optional[str]) -> bool:
        """Whether a saved row is still being answered: this turn's, or any pending or streaming one."""
        if not isinstance(query, dict):
            return False
        if in_flight_id and str(query.get("id") or "") == in_flight_id:
            return True
        return query.get("status") in ("pending", "streaming")

    @classmethod
    def _turn_position(cls, queries: List[Dict], in_flight_id: Optional[str]) -> tuple[int, int]:
        """Where this turn sits among the saved rows: ``(last row a summary may cover, its own position)``.

        Its own position is its reserved row when that row's id is saved, else
        the first of the trailing rows still being answered, or the next free
        position. A summary covers no row that is still being answered, so the
        first answer is the summary's bound; the rows between it and the turn
        are replayed.
        """
        turn = next(
            (
                index
                for index, query in enumerate(queries)
                if in_flight_id and isinstance(query, dict) and str(query.get("id") or "") == in_flight_id
            ),
            None,
        )
        if turn is None:
            turn = len(queries)
            while turn > 0 and cls._is_in_flight_row(queries[turn - 1], in_flight_id):
                turn -= 1
        first_unsettled = next(
            (index for index, query in enumerate(queries[:turn]) if cls._is_in_flight_row(query, in_flight_id)),
            turn,
        )
        return first_unsettled - 1, turn

    @staticmethod
    def _nothing_to_summarize(conversation: Optional[Dict]) -> bool:
        """The synthetic conversation holds only the stubbed current turn."""
        queries = (conversation or {}).get("queries") or []
        if not queries:
            return False
        return all(
            q.get("prompt") == CURRENT_TURN_STUB
            and not q.get("tool_calls")
            and not q.get("response")
            for q in queries
        )

    @staticmethod
    def _restore_current_turn(
        rebuilt: Optional[List[Dict]], turn: Optional[Dict]
    ) -> Optional[List[Dict]]:
        """Put the current turn's message back after the summary, verbatim."""
        if rebuilt is None or turn is None:
            return rebuilt
        rebuilt = [m for m in rebuilt if m is not turn]
        if rebuilt and rebuilt[-1].get("role") == "user" and rebuilt[-1].get("content") in (
            _CONTINUATION_PROMPT,
            CURRENT_TURN_STUB,
        ):
            rebuilt = rebuilt[:-1]
        rebuilt.append(turn)
        return rebuilt

    def _rebuild_messages_after_compression(
        self,
        messages: List[Dict],
        compressed_summary: Optional[str],
        recent_queries: List[Dict],
        include_current_execution: bool = False,
        include_tool_calls: bool = False,
    ) -> Optional[List[Dict]]:
        """
        Rebuild the message list after compression so tool execution can continue.

        Delegates to MessageBuilder for the actual reconstruction.
        """
        from docsgpt.api.answer.services.compression.message_builder import (
            MessageBuilder,
        )

        return MessageBuilder.rebuild_messages_after_compression(
            messages=messages,
            compressed_summary=compressed_summary,
            recent_queries=recent_queries,
            include_current_execution=include_current_execution,
            include_tool_calls=include_tool_calls,
        )

    @staticmethod
    def _carry_current_summary(conversation: Dict, agent) -> Dict:
        """Attach the summary the agent is already running under as the
        synthetic conversation's latest compression point.

        The synthetic conversation is rebuilt from the in-flight messages,
        which hold only the turns replayed this turn plus the current one;
        the earlier history exists solely as the summary in the system
        prompt. Without this point the compressor would summarise the recent
        turns alone and the new summary would replace, not extend, the old
        one. ``query_index`` is -1 because every synthetic query is newer
        than the summary.
        """
        summary = getattr(agent, "compressed_summary", None)
        if not conversation or not summary or not str(summary).strip():
            return conversation
        from docsgpt.api.answer.services.compression.token_counter import (
            TokenCounter,
        )

        tokens = TokenCounter.count_message_tokens([{"content": summary}])
        conversation["compression_metadata"] = {
            "is_compressed": True,
            "compression_points": [
                {
                    "timestamp": getattr(agent, "last_compression_at", None),
                    "query_index": -1,
                    "compressed_summary": summary,
                    "compressed_token_count": tokens,
                    "original_token_count": tokens,
                    "carried": True,
                }
            ],
        }
        return conversation

    @staticmethod
    def _reset_responses_chain(agent, metadata) -> None:
        """After a compression the rebuilt local messages ARE the context.

        Forget the provider-side chain so the next call is not prepended with
        the uncompressed transcript (prod: 236k input tokens billed for a
        four-message rebuilt input), and stamp the compression epoch so later
        turns do not chain onto pre-compression responses either.
        """
        starter = getattr(getattr(agent, "llm", None), "start_responses_turn", None)
        if callable(starter):
            starter(reason="compression")
        timestamp = getattr(metadata, "timestamp", None)
        if timestamp is not None:
            agent.last_compression_at = timestamp

    @staticmethod
    def _end_compression_for_turn(agent) -> tuple[bool, None]:
        """Record that this turn's context cannot be compressed any further.

        Pruning back to the question used to stand in for a compression
        that could not shrink the turn. It dropped the turn's own tool
        results, so the model read the same files again, crossed the
        threshold again and paid for another failed compression call, round
        after round. The tool loop ends instead: the model answers from what
        it has, and no further compression is tried this turn.

        Args:
            agent: The agent running the turn.

        Returns:
            ``(False, None)``: no rebuilt messages.
        """
        agent._compression_exhausted = True
        return False, None

    def _perform_mid_execution_compression(
        self, agent, messages: List[Dict]
    ) -> tuple[bool, Optional[List[Dict]]]:
        """
        Perform compression during tool execution and rebuild messages.

        Uses the new orchestrator for simplified compression.

        Args:
            agent: The agent instance
            messages: Current conversation messages

        Returns:
            (success: bool, rebuilt_messages: Optional[List[Dict]])
        """
        try:
            from docsgpt.api.answer.services.compression import (
                CompressionOrchestrator,
            )
            from docsgpt.api.answer.services.compression.types import (
                latest_usable_compression_point,
            )
            from docsgpt.api.answer.services.conversation_service import (
                ConversationService,
            )

            # Only earlier history and this turn's tool work are summarized;
            # the turn's own message and files are carried over verbatim.
            summarizable, turn = self._split_current_turn(agent, messages)
            conversation_service = ConversationService()
            orchestrator = CompressionOrchestrator(conversation_service)

            # Get conversation from database (may be None for new sessions)
            conversation = conversation_service.get_conversation(
                agent.conversation_id, agent.initial_user_id
            )

            persist_query_index = None
            turn_index = None
            in_flight_id = self._in_flight_message_id(agent)
            persist_point = False
            if conversation:
                persist_point = bool(in_flight_id) and any(
                    isinstance(q, dict) and str(q.get("id") or "") == in_flight_id
                    for q in conversation.get("queries") or []
                )
                # Merge current in-flight messages (including tool calls).
                # The synthetic conversation holds only the turns replayed
                # this turn plus the in-flight one, so the summary already in
                # the system prompt rides along as its latest point, and the
                # persisted point is indexed against the SAVED conversation,
                # not this shortened list. It stops before this turn's own
                # row: the answer is not written yet, so the next turn must
                # replay the row rather than treat it as summarized.
                persist_query_index, turn_index = self._turn_position(
                    conversation.get("queries") or [], in_flight_id
                )
                bound = getattr(agent, "history_bound", None)
                if isinstance(bound, int) and not isinstance(bound, bool):
                    # What the turn's history held when it started is what
                    # the summary holds; a row answered since is not in it.
                    persist_query_index = min(bound, turn_index - 1)
                else:
                    # Without the bound (a turn resumed from a state saved
                    # before it existed) nothing says which rows the summary
                    # holds: it serves this turn and is not stored.
                    persist_point = False
                    # The summary in play already covers the saved point, so
                    # the new one covers at least as much, never this turn.
                    saved_point = latest_usable_compression_point(
                        (conversation.get("compression_metadata") or {}).get("compression_points")
                    )
                    try:
                        covered = int(saved_point.get("query_index")) if saved_point else -1
                    except (TypeError, ValueError):
                        covered = -1
                    persist_query_index = max(persist_query_index, min(covered, turn_index - 1))
                conversation_from_msgs = self._build_conversation_from_messages(without_pages(agent, summarizable))
                if self._nothing_to_summarize(conversation_from_msgs):
                    logger.info(
                        "Mid-execution compression skipped: nothing but the current "
                        "turn, which is never summarized"
                    )
                    return False, None
                if conversation_from_msgs:
                    conversation = self._carry_current_summary(
                        conversation_from_msgs, agent
                    )
            else:
                logger.warning(
                    "Could not load conversation for compression; attempting in-memory compression"
                )
                return self._perform_in_memory_compression(agent, messages)

            # Use orchestrator to perform compression. ``model_user_id``
            # keeps BYOM registry resolution scoped to the model owner
            # (shared-agent dispatch) while ``user_id`` stays the caller
            # for the conversation access check.
            result = orchestrator.compress_mid_execution(
                conversation_id=agent.conversation_id,
                user_id=agent.initial_user_id,
                model_user_id=getattr(agent, "model_user_id", None),
                model_id=agent.model_id,
                decoded_token=getattr(agent, "decoded_token", {}),
                current_conversation=conversation,
                persist_query_index=persist_query_index,
                turn_index=turn_index,
                turn_message_id=in_flight_id,
                # Stored only for a turn whose own row is saved: an edit can
                # then drop the point, or refuse it once the row is gone.
                persist_point=persist_point,
                excluded_failed=getattr(agent, "excluded_failed", None),
                history_snapshot=getattr(agent, "history_snapshot", None),
            )

            if not result.success:
                logger.warning(f"Mid-execution compression failed: {result.error}")
                return self._end_compression_for_turn(agent)

            if not result.compression_performed:
                logger.warning("Compression not performed")
                return False, None

            # Check if compression actually reduced tokens — and produced
            # anything at all: a 0-token "summary" replaced a 494k-token
            # conversation with nothing in prod (2026-08-27).
            if result.metadata:
                if (
                    result.metadata.compressed_token_count <= 0
                    or result.metadata.compressed_token_count
                    >= result.metadata.original_token_count
                ):
                    logger.warning(
                        "Compression did not reduce token count (or produced an "
                        "empty summary); ending the tool loop"
                    )
                    return self._end_compression_for_turn(agent)

                logger.info(
                    f"Mid-execution compression successful - ratio: {result.metadata.compression_ratio:.1f}x, "
                    f"saved {result.metadata.original_token_count - result.metadata.compressed_token_count} tokens"
                )

            # ``compress_mid_execution`` already wrote the compression point.
            agent.compressed_summary = result.compressed_summary
            self._reset_responses_chain(agent, result.metadata)

            # Reset the context limit flag so tools can continue
            agent.context_limit_reached = False
            agent.current_token_count = 0

            # Rebuild messages. This turn's own row is in the recent queries
            # now, but its message is restored below, verbatim.
            recent_queries = [
                q
                for q in result.recent_queries or []
                if not self._is_in_flight_row(q, in_flight_id)
            ]
            rebuilt_messages = self._rebuild_messages_after_compression(
                messages,
                result.compressed_summary,
                recent_queries,
                include_current_execution=False,
                include_tool_calls=False,
            )
            rebuilt_messages = self._restore_current_turn(rebuilt_messages, turn)

            if rebuilt_messages is None:
                return False, None

            return True, rebuilt_messages

        except Exception as e:
            if is_budget_exhausted(e):
                raise
            logger.error(
                f"Error performing mid-execution compression: {str(e)}", exc_info=True
            )
            return False, None

    def _perform_in_memory_compression(
        self, agent, messages: List[Dict]
    ) -> tuple[bool, Optional[List[Dict]]]:
        """
        Fallback compression path when the conversation is not yet persisted.

        Uses CompressionService directly without DB persistence.
        """
        try:
            from docsgpt.api.answer.services.compression.service import (
                CompressionService,
            )
            from docsgpt.core.model_utils import (
                get_api_key_for_provider,
                get_provider_from_model_id,
            )
            from docsgpt.core.settings import settings
            from docsgpt.llm.llm_creator import LLMCreator

            summarizable, turn = self._split_current_turn(agent, messages)
            conversation = self._build_conversation_from_messages(without_pages(agent, summarizable))
            if not conversation:
                logger.warning(
                    "Cannot perform in-memory compression: no user/assistant turns found"
                )
                return False, None
            if self._nothing_to_summarize(conversation):
                logger.info(
                    "In-memory compression skipped: nothing but the current turn, "
                    "which is never summarized"
                )
                return False, None
            # The summary already in play must survive this compression too.
            conversation = self._carry_current_summary(conversation, agent)

            compression_model = (
                settings.COMPRESSION_MODEL_OVERRIDE
                if settings.COMPRESSION_MODEL_OVERRIDE
                else agent.model_id
            )
            agent_decoded = getattr(agent, "decoded_token", None)
            caller_sub = (
                agent_decoded.get("sub")
                if isinstance(agent_decoded, dict)
                else None
            )
            # Use model-owner scope (mirrors orchestrator path) so
            # shared-agent owner-BYOM resolves under the owner's layer.
            compression_user_id = (
                getattr(agent, "model_user_id", None) or caller_sub
            )
            provider = get_provider_from_model_id(
                compression_model, user_id=compression_user_id
            )
            api_key = get_api_key_for_provider(provider)
            compression_llm = LLMCreator.create_llm(
                provider,
                api_key,
                getattr(agent, "user_api_key", None),
                getattr(agent, "decoded_token", None),
                model_id=compression_model,
                agent_id=getattr(agent, "agent_id", None),
                model_user_id=compression_user_id,
                stateless=True,
            )
            # Side-channel LLM tag — see ``orchestrator.py`` for rationale.
            compression_llm._token_usage_source = "compression"
            compression_llm._request_id = getattr(agent, "_request_id", None) \
                or getattr(getattr(agent, "llm", None), "_request_id", None)

            # Create service without DB persistence capability
            compression_service = CompressionService(
                llm=compression_llm,
                model_id=compression_model,
                conversation_service=None,  # No DB updates for in-memory
            )

            queries_count = len(conversation.get("queries", []))
            compress_up_to = queries_count - 1

            if compress_up_to < 0 or queries_count == 0:
                logger.warning("Not enough queries to compress in-memory context")
                return False, None

            try:
                metadata = compression_service.compress_conversation(
                    conversation,
                    compress_up_to_index=compress_up_to,
                )
            except ValueError:
                # compress_conversation raises when the summary is not
                # smaller than the original (negative-savings guard). For
                # the in-memory path that is not fatal — fall back to
                # minimal pruning and keep the tool loop running.
                metadata = None

            # If compression doesn't reduce tokens, fall back to minimal pruning
            if metadata is None or (
                metadata.compressed_token_count
                >= metadata.original_token_count
            ):
                logger.warning(
                    "In-memory compression did not reduce token count; ending the tool loop"
                )
                return self._end_compression_for_turn(agent)

            # Attach metadata to a copy of the synthetic conversation (the
            # one handed to the compressor keeps its carried point).
            context_conversation = {
                **conversation,
                "compression_metadata": {
                    "is_compressed": True,
                    "compression_points": [metadata.to_dict()],
                },
            }

            compressed_summary, recent_queries = (
                compression_service.get_compressed_context(context_conversation)
            )

            agent.compressed_summary = compressed_summary
            # Not persisted: the point is indexed against the synthetic
            # conversation, not the saved one, so it holds for this turn only.
            self._reset_responses_chain(agent, metadata)
            agent.context_limit_reached = False
            agent.current_token_count = 0

            rebuilt_messages = self._rebuild_messages_after_compression(
                messages,
                compressed_summary,
                recent_queries,
                include_current_execution=False,
                include_tool_calls=False,
            )
            rebuilt_messages = self._restore_current_turn(rebuilt_messages, turn)
            if rebuilt_messages is None:
                return False, None

            logger.info(
                f"In-memory compression successful - ratio: {metadata.compression_ratio:.1f}x, "
                f"saved {metadata.original_token_count - metadata.compressed_token_count} tokens"
            )
            return True, rebuilt_messages

        except Exception as e:
            if is_budget_exhausted(e):
                raise
            logger.error(
                f"Error performing in-memory compression: {str(e)}", exc_info=True
            )
            return False, None

    @staticmethod
    def _set_context_room(agent, messages: List[Dict]) -> None:
        """Hand the executor the context left below the compression threshold."""
        executor = getattr(agent, "tool_executor", None)
        room_of = getattr(agent, "_context_room_tokens", None)
        if executor is None or not callable(room_of):
            return
        try:
            executor.context_room_tokens = room_of(messages)
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.debug("Could not size the context room for tools", exc_info=True)

    @staticmethod
    def _next_context_epoch(agent) -> None:
        """Start a new read epoch on the executor after a compression."""
        executor = getattr(agent, "tool_executor", None)
        if executor is None:
            return
        try:
            executor.context_epoch = int(getattr(executor, "context_epoch", 0) or 0) + 1
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.debug("Could not advance the context epoch", exc_info=True)

    def _skip_looping_calls(self, tool_calls: List[ToolCall], messages: List[Dict]) -> Generator:
        """Answer a looping round's calls as skipped instead of running them again.

        Args:
            tool_calls: The round's repeated tool calls.
            messages: Current conversation history, returned unchanged.

        Returns:
            ``(messages, None)``, as ``handle_tool_calls`` returns.
        """
        for call in tool_calls:
            trace_unexecuted_tool_call(
                call,
                {"tool_name": "system", "action_name": call.name, "status": "skipped"},
            )
            yield {
                "type": "tool_call",
                "data": {
                    "tool_name": "system",
                    "call_id": call.id,
                    "action_name": call.name,
                    "arguments": {},
                    "result": "Skipped: the same tool call was repeated too many times.",
                    "status": "skipped",
                },
            }
        return messages, None

    def handle_tool_calls(
        self,
        agent,
        tool_calls: List[ToolCall],
        tools_dict: Dict,
        messages: List[Dict],
        reasoning_content: str = "",
    ) -> Generator:
        """
        Execute tool calls and update conversation history.

        When a tool requires approval or client-side execution, it is
        collected as a pending action instead of being executed.  The
        generator returns ``(updated_messages, pending_actions)`` where
        *pending_actions* is ``None`` when every tool was executed
        normally, or a list of dicts describing actions the client must
        resolve before the LLM loop can continue.

        Args:
            agent: The agent instance
            tool_calls: List of tool calls to execute
            tools_dict: Available tools dictionary
            messages: Current conversation history
            reasoning_content: Reasoning text emitted by the model
                before these tool calls. Attached to the recorded
                assistant message so providers that require reasoning
                to round-trip (DeepSeek thinking mode) accept the
                follow-up request.

        Returns:
            Tuple of (updated_messages, pending_actions).
            pending_actions is None if all tools executed, otherwise a list.
        """
        updated_messages = messages.copy()
        pending_actions: List[Dict] = []

        # One assistant message carries the WHOLE parallel batch, followed by
        # one tool message per call — the layout every provider expects, and
        # the one the resume (``BaseAgent._resume_*``) and history-replay
        # (``BaseAgent._build_messages``) paths already emit.
        #
        # Emitting a separate assistant message per call breaks chained
        # Responses requests: ``_trim_for_previous_response`` re-sends only
        # what follows the LAST assistant message, so every output except the
        # final one was dropped and the provider rejected the request with
        # "No tool output found for function call <first unpaired call>".
        batch_assistant: Optional[Dict[str, Any]] = None

        def _declare_call(tool_call_obj: Dict[str, Any]) -> None:
            """Add ``tool_call_obj`` to the batch's assistant message,
            creating (and appending) that message on first use."""
            nonlocal batch_assistant
            if batch_assistant is None:
                batch_assistant = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [],
                }
                # Reasoning rides once on the batch message; DeepSeek thinking
                # mode rejects an active-turn assistant message without it.
                if reasoning_content:
                    batch_assistant["reasoning_content"] = reasoning_content
                updated_messages.append(batch_assistant)
            batch_assistant["tool_calls"].append(tool_call_obj)

        # ``ask_user`` is honoured only as the round's one call.
        executor = getattr(agent, "tool_executor", None)
        if executor is not None:
            executor.calls_this_round = len(tool_calls)

        for i, call in enumerate(tool_calls):
            # Check context limit before executing tool call
            if hasattr(agent, '_check_context_limit') and agent._check_context_limit(updated_messages):
                # Context limit reached - attempt mid-execution compression
                compression_attempted = False
                compression_successful = False

                try:
                    from docsgpt.core.settings import settings
                    compression_enabled = settings.ENABLE_CONVERSATION_COMPRESSION
                except Exception as exc:
                    if is_budget_exhausted(exc):
                        raise
                    compression_enabled = False
                # A compression that could not reduce this turn will not do
                # better a round later; each try is another LLM call.
                if getattr(agent, "_compression_exhausted", False) is True:
                    compression_enabled = False

                if compression_enabled:
                    compression_attempted = True
                    try:
                        logger.info(
                            f"Context limit reached with {len(tool_calls) - i} remaining tool calls. "
                            f"Attempting mid-execution compression..."
                        )

                        # Trigger mid-execution compression (DB-backed if available, otherwise in-memory)
                        compression_successful, rebuilt_messages = self._perform_mid_execution_compression(
                            agent, updated_messages
                        )

                        if compression_successful and rebuilt_messages is not None:
                            # Update the messages list with rebuilt compressed version
                            updated_messages = rebuilt_messages
                            # Earlier tool results are folded into the summary
                            # now, so a repeated read is a real read again.
                            self._next_context_epoch(agent)
                            # The rebuilt list no longer contains the batch
                            # message we were appending to, so mutating it
                            # would be a silent no-op. Start a fresh one for
                            # the remaining calls; each assistant message
                            # still owns exactly the results that follow it.
                            batch_assistant = None

                            # Yield compression success message
                            yield {
                                "type": "info",
                                "data": {
                                    "message": "Context window limit reached. Compressed conversation history to continue processing."
                                }
                            }

                            logger.info(
                                f"Mid-execution compression successful. Continuing with {len(tool_calls) - i} remaining tool calls."
                            )
                            # Proceed to execute the current tool call with the reduced context
                        else:
                            logger.warning("Mid-execution compression attempted but failed. Skipping remaining tools.")
                        if compression_successful:
                            over_model_after = getattr(agent, "_over_model_threshold", None)
                            if callable(over_model_after) and over_model_after(updated_messages) is True:
                                # Smaller, yet still past the model's own threshold:
                                # the turn answers with what it has, as when a
                                # compression cannot reduce it.
                                logger.warning(
                                    "Context still past the model threshold after compression; "
                                    "skipping remaining tools."
                                )
                                agent._compression_exhausted = True
                                compression_successful = False
                    except Exception as e:
                        if is_budget_exhausted(e):
                            raise
                        logger.error(f"Error during mid-execution compression: {str(e)}", exc_info=True)
                        compression_attempted = True
                        compression_successful = False

                # If compression wasn't attempted or failed, skip remaining
                # tools, unless only the agent's context limit was crossed:
                # that limit is a budget, and the model can still take more.
                over_model = getattr(agent, "_over_model_threshold", None)
                if not compression_successful and (
                    not callable(over_model) or over_model(updated_messages)
                ):
                    if i == 0:
                        # Special case: limit reached before executing any tools
                        # This can happen when previous tool responses pushed context over limit
                        if compression_attempted:
                            logger.warning(
                                f"Context limit reached before executing any tools. "
                                f"Compression attempted but failed. "
                                f"Skipping all {len(tool_calls)} pending tool call(s). "
                                f"This typically occurs when previous tool responses contained large amounts of data."
                            )
                        else:
                            logger.warning(
                                f"Context limit reached before executing any tools. "
                                f"Skipping all {len(tool_calls)} pending tool call(s). "
                                f"This typically occurs when previous tool responses contained large amounts of data. "
                                f"Consider enabling compression or using a model with larger context window."
                            )
                    else:
                        # Normal case: executed some tools, now stopping
                        tool_word = "tool call" if i == 1 else "tool calls"
                        remaining = len(tool_calls) - i
                        remaining_word = "tool call" if remaining == 1 else "tool calls"
                        if compression_attempted:
                            logger.warning(
                                f"Context limit reached after executing {i} {tool_word}. "
                                f"Compression attempted but failed. "
                                f"Skipping remaining {remaining} {remaining_word}."
                            )
                        else:
                            logger.warning(
                                f"Context limit reached after executing {i} {tool_word}. "
                                f"Skipping remaining {remaining} {remaining_word}. "
                                f"Consider enabling compression or using a model with larger context window."
                            )

                    # Mark remaining tools as skipped
                    for remaining_call in tool_calls[i:]:
                        trace_unexecuted_tool_call(
                            remaining_call,
                            {"tool_name": "system", "action_name": remaining_call.name, "status": "skipped"},
                        )
                        skip_message = {
                            "type": "tool_call",
                            "data": {
                                "tool_name": "system",
                                "call_id": remaining_call.id,
                                "action_name": remaining_call.name,
                                "arguments": {},
                                "result": "Skipped: Context limit reached. Too many tool calls in conversation.",
                                "status": "skipped"
                            }
                        }
                        yield skip_message

                    # Set flag on agent
                    agent.context_limit_reached = True
                    break

            # Tell the tools how much context a result may still take.
            self._set_context_room(agent, updated_messages)

            # A held-back action the model called is declared from now on, run or refused.
            from docsgpt.agents.tool_search import activate_called

            activate_called(getattr(agent, "tool_executor", None), call.name)

            if call.cut_off:
                yield from self._refuse_cut_off_call(agent, tools_dict, call, updated_messages, _declare_call)
                continue

            # ---- Pause check: approval / client-side execution ----
            llm_class = agent.llm.__class__.__name__
            pause_info = agent.tool_executor.check_pause(
                tools_dict, call, llm_class
            )
            if pause_info and pause_info.get("pause_type") == ask_user.QUESTIONS_BLOCKED:
                # Question cards an output control blocked: nothing of the
                # call is shown, traced or kept; the turn ends on the block
                # (``_take_questions_block``).
                continue
            if pause_info:
                # A refused call (headless runs, and refusals in any turn: a
                # secret reference the tool can't take, an admin's read-only
                # connector, an API caller's write on the owner's account):
                # answer it with the refusal so the LLM carries on instead of
                # stalling on a pause nobody will resolve, journal it, and keep
                # it on the message as a failed call.
                if pause_info.get("pause_type") == "headless_denied":
                    from docsgpt.agents.tool_executor import (
                        record_refused_call,
                        refusal_texts,
                    )

                    deny_reason = pause_info.get("deny_reason") or "This tool can't run here."
                    model_text, journal_error = refusal_texts(agent.tool_executor, deny_reason)
                    # A refusal worded for the model already (``ask_user``) is sent as it is.
                    if isinstance(pause_info.get("model_text"), str):
                        model_text = pause_info["model_text"]
                    args_str = (
                        json.dumps(call.arguments)
                        if isinstance(call.arguments, dict)
                        else (call.arguments or "{}")
                    )
                    tool_call_obj = {
                        "id": pause_info["call_id"],
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": args_str,
                        },
                    }
                    if getattr(call, "thought_signature", None):
                        tool_call_obj["thought_signature"] = call.thought_signature
                    _declare_call(tool_call_obj)
                    denial_call = ToolCall(
                        id=pause_info["call_id"],
                        name=call.name,
                        arguments=call.arguments,
                    )
                    updated_messages.append(
                        self.create_tool_message(denial_call, model_text)
                    )
                    # Only a run nobody watches reports what it was refused.
                    if getattr(agent.tool_executor, "headless", False) and isinstance(
                        getattr(agent.tool_executor, "headless_denials", None), list
                    ):
                        agent.tool_executor.headless_denials.append(pause_info)
                    refused = record_refused_call(
                        agent.tool_executor,
                        pause_info,
                        reason=deny_reason,
                        model_text=model_text,
                        journal_error=journal_error,
                    )
                    # The trace keeps telling a refusal from a failed run.
                    trace_unexecuted_tool_call(call, {**refused, "status": "denied"})
                    yield {"type": "tool_call", "data": dict(refused)}
                    continue
                # Yield pause event so the client knows this tool is waiting
                pause_data = ask_user.pending_call_card(pause_info)
                trace_unexecuted_tool_call(call, pause_data)
                yield {"type": "tool_call", "data": pause_data}
                pending_actions.append(pause_info)
                # Do NOT add messages for pending tools here.
                # They will be added on resume to keep call/result pairs together.
                continue

            # A stable tool called again with the same arguments: the model
            # gets the earlier result instead of a second run.
            stable_key = self._stable_result_key(agent, tools_dict, call)
            earlier = getattr(self, "_stable_results", {}).get(stable_key) if stable_key else None
            if earlier is not None:
                yield from self._answer_repeated_call(agent, call, earlier, updated_messages, _declare_call)
                continue
            # A search past the turn's search limit is not run; the next call has no tools.
            if self._tool_name_of(agent, tools_dict, call) in _SEARCH_TOOLS and not take_search_call(executor):
                yield from self._refuse_search_over_limit(call, updated_messages, _declare_call)
                continue

            # One assistant(tool_calls) message per call: track whether the
            # success path already appended it so the except below doesn't
            # add a second one when create_tool_message fails post-append.
            assistant_appended = False
            try:
                self.tool_calls.append(call)
                tool_executor_gen = agent._execute_tool_action(tools_dict, call)
                while True:
                    try:
                        yield next(tool_executor_gen)
                    except StopIteration as e:
                        tool_response, call_id = e.value
                        break
                # The journal / persisted conversation received the full
                # result inside the executor; the model gets a bounded copy,
                # or a ref to the whole result it can query.
                raw_response = tool_response
                tool_response = bound_tool_result_for_llm(
                    agent,
                    tools_dict,
                    call_id,
                    tool_response,
                    tool=call.name,
                    final=getattr(self, "_final_tool_round", False) is True,
                )

                # Standard internal format: assistant message with tool_calls array
                args_str = (
                    json.dumps(call.arguments)
                    if isinstance(call.arguments, dict)
                    else call.arguments
                )
                tool_call_obj = {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": args_str,
                    },
                }
                # Preserve thought_signature for Google Gemini 3 models
                if call.thought_signature:
                    tool_call_obj["thought_signature"] = call.thought_signature

                _declare_call(tool_call_obj)
                assistant_appended = True

                # The tool result's tool_call_id must match the id put on the
                # assistant tool_call above (``call_id`` — a synthesized UUID
                # when the provider omitted an id), not the raw ``call.id`` which
                # may be empty. A mismatch orphans the tool message and 400s the
                # next completion ("'tool' must be a response to a preceding
                # message with 'tool_calls'").
                resolved_call = ToolCall(
                    id=call_id, name=call.name, arguments=call.arguments
                )
                updated_messages.append(
                    take_tool_images(agent.tool_executor, self.create_tool_message(resolved_call, tool_response))
                )
                if stable_key:
                    self._keep_stable_result(
                        stable_key, agent, call_id, tool_response, raw_response,
                        max_tokens=_action_result_max_tokens(tools_dict, executor, call.name),
                    )
            except Exception as e:
                if is_budget_exhausted(e):
                    raise
                logger.error(f"Error executing tool: {str(e)}", exc_info=True)
                # The error tool message's tool_call_id must match the
                # tool_call id declared on the batch assistant message. When
                # the success path already declared this call that id is the
                # executor-returned ``call_id``; otherwise the except declares
                # it below from ``call.id``.
                error_id = call_id if assistant_appended else call.id
                error_call = ToolCall(
                    id=error_id, name=call.name, arguments=call.arguments
                )
                error_response = f"Error executing tool: {str(e)}"
                # Mirror the success path: every tool message must answer a
                # call declared on the batch assistant message, or the next
                # provider completion 400s. Skip re-declaring when the success
                # path already did it for this call — a create_tool_message
                # failure after that point would otherwise declare the call
                # twice and 400 the same way an orphan tool message does.
                if not assistant_appended:
                    args_str = (
                        json.dumps(call.arguments)
                        if isinstance(call.arguments, dict)
                        else call.arguments
                    )
                    tool_call_obj = {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": args_str,
                        },
                    }
                    if call.thought_signature:
                        tool_call_obj["thought_signature"] = call.thought_signature
                    _declare_call(tool_call_obj)

                error_message = self.create_tool_message(error_call, error_response)
                updated_messages.append(error_message)
                # Images a failed call queued are not its result.
                take_tool_images(agent.tool_executor, {})

                mapping = agent.tool_executor._name_to_tool
                if call.name in mapping:
                    resolved_tool_id, _ = mapping[call.name]
                    tool_name = tools_dict.get(resolved_tool_id, {}).get(
                        "name", "unknown_tool"
                    )
                else:
                    tool_name = "unknown_tool"
                full_action_name = call.name
                yield {
                    "type": "tool_call",
                    "data": {
                        "tool_name": tool_name,
                        "call_id": call.id,
                        "action_name": full_action_name,
                        "arguments": call.arguments,
                        "error": error_response,
                        "status": "error",
                    },
                }
        return updated_messages, pending_actions if pending_actions else None

    def _keep_stable_result(
        self, key: str, agent: Any, call_id: Optional[str], result: Any, raw: Any = None,
        *, max_tokens: Optional[int] = None,
    ) -> None:
        """Keep a stable tool's result, as the model saw it, for a repeat of the call this turn.

        A failed call is not kept, so a repeat runs again: one the executor
        recorded as failed, and a search that reports a failure or a timeout
        in its text (``_is_failed_result``).

        Args:
            key: ``_stable_result_key`` of the call.
            agent: The agent running the turn.
            call_id: The id the call ran under.
            result: The result the model got (after ``bound_tool_result_for_llm``).
            raw: The result before that bounding; kept only when it was bounded, so a
                repeat on a final round can be cut instead of replaying a stored ref.
            max_tokens: The original action override, or None to use the global cap.
        """
        record = _call_record(getattr(agent, "tool_executor", None), call_id) or {}
        if record.get("status", "completed") != "completed" or _is_failed_result(result if raw is None else raw):
            return
        results = getattr(self, "_stable_results", None)
        if not isinstance(results, dict):
            results = self._stable_results = {}
        results[key] = {
            "result": result,
            "raw": raw if raw is not None and raw is not result else None,
            "max_tokens": max_tokens,
            "call_id": call_id,
            "tool_name": record.get("tool_name"),
            "action_name": record.get("action_name"),
            "shown": record.get("result"),
        }

    def _refuse_search_over_limit(
        self,
        call: "ToolCall",
        messages: List[Dict],
        declare: Callable[[Dict[str, Any]], None],
    ) -> Generator:
        """Answer a search call past the turn's search limit without running it.

        Args:
            call: The search call.
            messages: The round's messages; the tool message is appended.
            declare: Adds the call to the round's assistant message.

        Yields:
            The call's ``tool_call`` event.
        """
        call_id = call.id or str(uuid.uuid4())
        args_str = json.dumps(call.arguments) if isinstance(call.arguments, dict) else (call.arguments or "{}")
        tool_call_obj: Dict[str, Any] = {
            "id": call_id,
            "type": "function",
            "function": {"name": call.name, "arguments": args_str},
        }
        if call.thought_signature:
            tool_call_obj["thought_signature"] = call.thought_signature
        declare(tool_call_obj)
        refused = ToolCall(id=call_id, name=call.name, arguments=call.arguments)
        messages.append(self.create_tool_message(refused, _SEARCH_LIMIT_RESULT))
        logger.warning("agent turn reached its search limit; %s call not run, forcing finalize", call.name)
        data = {
            "tool_name": "system",
            "call_id": call_id,
            "action_name": call.name,
            "arguments": _parsed_arguments(call.arguments) or {},
            "result": _SEARCH_LIMIT_RESULT,
            "status": "skipped",
        }
        trace_unexecuted_tool_call(call, data)
        yield {"type": "tool_call", "data": data}

    def _cut_off_ends_turn(self, agent: Any, calls: List["ToolCall"]) -> bool:
        """Mark the unfinished call of a round that was cut off; the turn's second one closes the tools.

        Args:
            agent: The agent running the turn.
            calls: The round's calls; the unfinished one is changed in place.

        Returns:
            True when a call was cut off in a turn whose output the caller limits: nothing of the round runs,
            and the answer ends there, as cut-off text does.
        """
        if not mark_cut_off_call(calls, agent.tools):
            return False
        if _caller_limits_output(agent):
            return True
        self._tools_closed = self._tools_closed or self._call_cut_off
        self._call_cut_off = True
        return False

    def _refuse_cut_off_call(
        self,
        agent: Any,
        tools_dict: Optional[Dict],
        call: "ToolCall",
        messages: List[Dict],
        declare: Callable[[Dict[str, Any]], None],
    ) -> Generator:
        """Answer a cut-off call as failed, without running it.

        Args:
            agent: The agent running the turn.
            tools_dict: The turn's tools.
            call: The cut-off call.
            messages: The round's messages; the tool message is appended.
            declare: Adds the call to the round's assistant message.

        Yields:
            The call's ``tool_call`` event.
        """
        call.id = call.id or str(uuid.uuid4())
        declare({"id": call.id, "type": "function", "function": {"name": call.name, "arguments": "{}"}})
        result = _CUT_OFF_AGAIN_RESULT if self._tools_closed else CUT_OFF_RESULT
        messages.append(self.create_tool_message(call, result))
        yield {"type": "tool_call", "data": dict(record_cut_off_call(agent, tools_dict, call, result))}

    def _answer_repeated_call(
        self,
        agent: Any,
        call: "ToolCall",
        earlier: Dict[str, Any],
        messages: List[Dict],
        declare: Callable[[Dict[str, Any]], None],
    ) -> Generator:
        """Answer a repeat of a stable tool call with the earlier result, without running the tool.

        The call is declared on the round's assistant message and answered
        with a tool message, as an executed call is.

        Args:
            agent: The agent running the turn.
            call: The repeated call.
            earlier: What ``_keep_stable_result`` kept for the first call.
            messages: The round's messages; the tool message is appended.
            declare: Adds the call to the round's assistant message.

        Yields:
            The call's ``tool_call`` event.
        """
        call_id = call.id or str(uuid.uuid4())
        args_str = json.dumps(call.arguments) if isinstance(call.arguments, dict) else (call.arguments or "{}")
        tool_call_obj: Dict[str, Any] = {
            "id": call_id,
            "type": "function",
            "function": {"name": call.name, "arguments": args_str},
        }
        if call.thought_signature:
            tool_call_obj["thought_signature"] = call.thought_signature
        declare(tool_call_obj)
        result = earlier.get("result")
        raw = earlier.get("raw")
        executor = getattr(agent, "tool_executor", None)
        limit = getattr(executor, "search_call_limit", 0)
        searches_spent = (
            getattr(executor, "search_limit_hit", False) is True
            or (isinstance(limit, int) and limit > 0 and getattr(executor, "search_calls", 0) >= limit)
        )
        final = (
            getattr(self, "_final_tool_round", False) is True
            or getattr(agent, "context_limit_reached", False) is True
            # No search can run after this round either, so a stored ref could not be read.
            or searches_spent
        )
        if final and raw is not None:
            # The first result went over the cap and may be a stored ref; no tool
            # can read one after this round, so the repeat gets it cut instead.
            result = _bound_tool_response_for_llm(raw, max_tokens=earlier.get("max_tokens"))
        text = result if isinstance(result, str) else json.dumps(result, default=str)
        answered = ToolCall(id=call_id, name=call.name, arguments=call.arguments)
        message = self.create_tool_message(answered, f"{_DUPLICATE_CALL_NOTE}\n\n{text}")
        messages.append(message)
        if not final and raw is not None:
            # A later call of this round may still close the tools; this message's ref is cut then.
            self.__dict__.setdefault("_replayed_refs", []).append((message, answered, raw, earlier.get("max_tokens")))
        shown = earlier.get("shown")
        data = {
            "tool_name": earlier.get("tool_name") or "system",
            "call_id": call_id,
            "action_name": earlier.get("action_name") or call.name,
            "arguments": _parsed_arguments(call.arguments) or {},
            "result": f"{_DUPLICATE_CALL_NOTE} {shown}" if isinstance(shown, str) else _DUPLICATE_CALL_NOTE,
            "status": "completed",
        }
        trace_unexecuted_tool_call(call, {**data, "status": "repeated"})
        logger.info("Repeated %s call answered from call %s of this turn", call.name, earlier.get("call_id"))
        yield {"type": "tool_call", "data": data}

    def _cut_replayed_refs(self, messages: List[Dict]) -> None:
        """Replace the stored-result refs repeats were answered with by the results cut, as the tools close.

        Args:
            messages: The messages the next, tool-less call sends; changed in place.
        """
        replayed = self.__dict__.pop("_replayed_refs", None) or []
        for message, call, raw, max_tokens in replayed:
            # The recorded message itself, by identity: a provider may reuse a call id across rounds.
            position = next((i for i, sent in enumerate(messages) if sent is message), None)
            if position is None:
                continue
            cut = _bound_tool_response_for_llm(raw, max_tokens=max_tokens)
            text = cut if isinstance(cut, str) else json.dumps(cut, default=str)
            messages[position] = self.create_tool_message(call, f"{_DUPLICATE_CALL_NOTE}\n\n{text}")

    @staticmethod
    def _take_questions_block(agent: Any) -> Optional[Dict]:
        """The event ending the turn when an output control blocked this round's question cards, taken once.

        Args:
            agent: The agent running the turn.

        Returns:
            The guardrail block event, or None when no cards were blocked.
        """
        executor = getattr(agent, "tool_executor", None)
        event = getattr(executor, "questions_blocked", None)
        if not isinstance(event, dict):
            return None
        executor.questions_blocked = None
        return event

    def handle_non_streaming(
        self, agent, response: Any, tools_dict: Dict, messages: List[Dict]
    ) -> Generator:
        """
        Handle non-streaming response flow.

        Args:
            agent: The agent instance
            response: Current LLM response
            tools_dict: Available tools dictionary
            messages: Conversation history

        Returns:
            Final response after processing all tool calls
        """
        self._start_turn()
        self._start_search_budget(agent)
        parsed = self._parse_for_response(agent, response)
        self.llm_calls.append(build_stack_data(agent.llm))

        iteration = 0
        max_iterations = _max_tool_iterations(agent)
        loop_detector = self._tool_loop

        def generate(sent: List[Dict], tools: Optional[List[Dict]]) -> tuple:
            """One model call after a tool round, and whether the round's results were withheld.

            A content refusal of the call answers once without the round's
            results and without tools (``_withhold_refused_round``).
            """
            from docsgpt.activity.flags import check_stream

            check_stream(getattr(getattr(agent, "tool_executor", None), "message_id", None))
            model = getattr(agent.llm, "model_id", None) or agent.model_id
            try:
                return agent.llm.gen(model=model, messages=sent, tools=tools), False
            except Exception as exc:
                withheld = self._withhold_refused_round(exc, sent)
                if withheld is None:
                    raise
            check_stream(getattr(getattr(agent, "tool_executor", None), "message_id", None))
            return agent.llm.gen(model=model, messages=withheld, tools=None), True

        while parsed.requires_tool_call:
            iteration += 1
            reasoning_for_round = parsed.reasoning_content or ""
            if parsed.finish_reason == "length" and self._cut_off_ends_turn(agent, parsed.tool_calls):
                break
            # Known before the tools run, so a round that ends the loop keeps its results whole.
            loop = loop_detector.record(parsed.tool_calls)
            # Past the cap the next call has no tools: a stored result could not be read.
            self._final_tool_round = (
                iteration >= max_iterations
                or loop_detector.stopped
                or self._tools_closed
                or self._deadline_passed(agent)
            )
            # A loop that went on after the warning is not run a further time.
            tool_handler_gen = (
                self._skip_looping_calls(parsed.tool_calls, messages)
                if loop == "stop"
                else self.handle_tool_calls(
                    agent,
                    parsed.tool_calls,
                    tools_dict,
                    messages,
                    reasoning_content=reasoning_for_round,
                )
            )
            before_round = messages
            while True:
                try:
                    yield next(tool_handler_gen)
                except StopIteration as e:
                    messages, pending_actions = e.value
                    break
            self._round_tool_call_ids = self._new_tool_call_ids(before_round, messages)

            # The round's question cards were blocked: the turn ends on the block.
            questions_block = self._take_questions_block(agent)
            if questions_block is not None:
                yield questions_block
                return ""

            # If tools need approval or client execution, pause the loop
            if pending_actions:
                agent._pending_continuation = {
                    "messages": without_pages(agent, messages),
                    "pending_tool_calls": pending_actions,
                    "tools_dict": tools_dict,
                    "reasoning_content": reasoning_for_round,
                }
                yield {
                    "type": "tool_calls_pending",
                    "data": {"pending_tool_calls": [ask_user.client_pending_call(c) for c in pending_actions]},
                }
                return ""

            # Cap reached: force one final tool-less call so the stream
            # always ends with content rather than cutting off. The
            # note rides as a USER turn, not a trailing system
            # message: strict chat templates (Cloudflare's qwen, prod
            # 2026-08-18) reject any request whose system message is not
            # at position 0 — 400 "System message must be at the
            # beginning" — killing the primary on the very turn meant to
            # wrap up. ``tools=None`` below enforces the cap regardless
            # of the role.
            # Past the context limit the turn wraps up too, as the streaming
            # loop does: the tools it skipped would only be asked for again.
            # So does a loop that went on after the model was warned of it,
            # and a turn past its deadline.
            limit_reached = getattr(agent, "context_limit_reached", False) is True
            cap_reached = iteration >= max_iterations
            deadline_reached = not (cap_reached or limit_reached or loop == "stop") and self._deadline_passed(agent)
            search_limited = self._search_limit_hit(agent)
            if (
                cap_reached
                or limit_reached
                or loop == "stop"
                or deadline_reached
                or search_limited
                or self._tools_closed
            ):
                if limit_reached:
                    note = _CONTEXT_LIMIT_NOTE
                    logger.warning("agent tool loop reached the context limit; forcing finalize")
                elif loop == "stop":
                    note = _LOOP_STOP_INSTRUCTION
                elif cap_reached:
                    note = _FINALIZE_INSTRUCTION
                    logger.warning("agent tool loop hit cap (%d); forcing finalize", max_iterations)
                elif deadline_reached:
                    note = _DEADLINE_NOTE
                    logger.warning(
                        "agent turn deadline (%ds) reached after %d tool round(s); forcing finalize",
                        _turn_deadline_seconds(agent),
                        iteration,
                    )
                elif search_limited:
                    note = _SEARCH_LIMIT_NOTE
                else:
                    note = None
                if note:
                    messages.append({"role": "user", "content": note})
                self._tools_closed = True
                self._cut_replayed_refs(messages)
                response, _ = generate(messages, None)
                parsed = self._parse_for_response(agent, response)
                self.llm_calls.append(build_stack_data(agent.llm))
                break
            if loop == "warn":
                messages.append({"role": "user", "content": _LOOP_WARNING})

            # ``agent.model_id`` is the registry id (a UUID for BYOM
            # records). Use the LLM's own model_id, which LLMCreator
            # already resolved to the upstream model name. Built-ins:
            # the two are equal; BYOM: the upstream name like
            # "mistral-large-latest" instead of the UUID.
            response, withheld = generate(messages, agent.tools)
            parsed = self._parse_for_response(agent, response)
            self.llm_calls.append(build_stack_data(agent.llm))
            if withheld:
                # The answer came without the refused results and without tools.
                break
        return parsed.content

    def handle_streaming(
        self,
        agent,
        response: Any,
        tools_dict: Dict,
        messages: List[Dict],
        _iteration: int = 0,
        _answer_recovered: bool = False,
    ) -> Generator:
        """
        Handle streaming response flow.

        Args:
            agent: The agent instance
            response: Current LLM response
            tools_dict: Available tools dictionary
            messages: Conversation history
            _answer_recovered: Set by the recovery branch to bound the
                empty-answer rescue to one attempt per stream — a recovery
                that itself ends reasoning-only must not recurse.

        Yields:
            Streaming response chunks
        """
        if _iteration == 0 and not _answer_recovered:
            self._start_turn()
            self._start_search_budget(agent)
        max_iterations = _max_tool_iterations(agent)
        buffer = ""
        tool_calls = {}
        reasoning_buffer = ""
        finish_reason = None
        # The calls the client was told of, by their place in the round.
        started: Set[int] = set()
        # Tracks whether any visible content reached the caller this
        # round. Distinct from ``buffer``/``finish_reason``: providers
        # emit content as bare strings (yielded straight through) and
        # also as ``parsed.content`` on choice objects; either counts.
        answered = False
        # Anything shown this round, reasoning included: a refused round is
        # answered again only while nothing of it was shown.
        shown = False

        # Consume the provider stream to exhaustion before acting on its
        # finish reason. Acting mid-iteration (as this loop used to) left
        # every tool round's generator abandoned until request teardown,
        # where all their usage-decorator ``finally`` blocks fired at once
        # and mis-billed each round with the shared ``_last_usage`` of the
        # final round (duplicate token_usage rows). Exhausting the stream
        # also delivers the terminal usage-only chunk (Chat Completions
        # ``stream_options.include_usage``), which arrives *after* the
        # finish_reason chunk — so provider-exact counts land before the
        # decorator persists this round's row.
        stream_iter = self._iterate_stream(response)
        while True:
            try:
                chunk = next(stream_iter)
            except StopIteration:
                break
            except Exception as exc:
                if is_budget_exhausted(exc):
                    raise
                # A failure in the trailing frames (usage chunk, [DONE])
                # after the round already finished must not fail — or
                # fallback-restream — an answer the user has fully
                # received. GeneratorExit/KeyboardInterrupt are
                # BaseException and still propagate.
                #
                # The handler-local ``finish_reason`` only ever sees
                # tool-call finishes (providers don't surface a parseable
                # "stop" chunk — content arrives as bare strings), so the
                # final answer round is covered by the LLM-level
                # ``_stream_reached_finish`` flag instead — checked on the
                # primary AND its fallback (whichever actually served the
                # stream).
                llm = getattr(agent, "llm", None)
                provider_finished = bool(
                    getattr(llm, "_stream_reached_finish", False)
                    or getattr(
                        getattr(llm, "_fallback_llm", None),
                        "_stream_reached_finish",
                        False,
                    )
                )
                # A content refusal is no trailing-frame failure: the provider
                # cut the answer off, and the flag only stops a fallback from
                # repeating what was shown. The chain is not followed: a
                # fallback that finished its answer after the primary was
                # refused raises trailing errors chained to that refusal.
                refused = _is_content_refusal(exc, chained=False)
                if not refused and (finish_reason is not None or provider_finished):
                    logger.warning(
                        "Provider stream failed after finish "
                        "(finish_reason=%s, provider_finished=%s); "
                        "ignoring trailing-frame failure",
                        finish_reason,
                        provider_finished,
                        exc_info=True,
                    )
                    break
                # The provider's content filter refused the last round's
                # tool results: answer once without them and without tools.
                withheld = None if shown else self._withhold_refused_round(exc, messages)
                if withheld is not None:
                    yield from self._answer_without_tools(
                        agent, tools_dict, withheld, _iteration, _answer_recovered
                    )
                    return
                raise
            if isinstance(chunk, dict) and chunk.get("type") == "thought":
                reasoning_buffer += chunk.get("thought") or ""
                shown = True
                yield chunk
                continue
            if isinstance(chunk, str):
                answered = shown = True
                yield chunk
                continue
            if is_call_started(chunk):
                yield from _calls_started(agent, [(chunk["position"], chunk["name"])], started)
                continue
            parsed = self._parse_for_response(agent, chunk)
            if parsed.reasoning_content:
                reasoning_buffer += parsed.reasoning_content

            if parsed.tool_calls:
                for call in parsed.tool_calls:
                    merge_tool_call(tool_calls, call)
                begun = ((position, call.name) for position, call in enumerate(tool_calls.values()))
                yield from _calls_started(agent, begun, started)
            if parsed.finish_reason == "tool_calls":
                finish_reason = "tool_calls"
                continue
            if parsed.content:
                buffer += parsed.content
                answered = shown = True
                yield buffer
                buffer = ""
            if parsed.finish_reason == "stop" and finish_reason is None:
                finish_reason = "stop"

        round_calls = list(tool_calls.values())
        # Some OpenAI-compatible servers end a stream without any finish reason.
        no_reason = finish_reason is None and getattr(responder(agent.llm), "_last_finish_reason", None) is None
        if round_calls and (no_reason or cut_off(agent.llm)):
            # The round was cut off after or within its calls: the whole
            # ones run, a half one is reported.
            finish_reason = "length" if self._cut_off_ends_turn(agent, round_calls) else "tool_calls"

        if finish_reason != "tool_calls":
            # Silent-loss recovery: the stream ended cleanly (finish=stop
            # or plain exhaustion) but never yielded a visible answer,
            # and the model actually did work (thoughts non-empty).
            structured_output = (
                getattr(agent, "json_schema", None)
                or getattr(agent, "json_object", False)
            )
            if (
                not answered
                and finish_reason != "length"  # the caller's limit ended the answer
                and reasoning_buffer
                and not _answer_recovered
                and not structured_output
            ):
                logger.warning(
                    "Stream ended reasoning-only (%d chars of thought, "
                    "0 answer bytes); re-sending once.",
                    len(reasoning_buffer),
                )
                enforce = getattr(agent, "_enforce_context_window", None)
                if callable(enforce):
                    messages = enforce(messages)
                # Mirror the finalize-round contract at the bottom of
                # this method: when the cap or context limit already
                # forced ``tools=None`` (with an accompanying "no more
                # tools" user-turn instruction), the recovery must not reopen
                # tools, or the model could run one extra tool call past
                # the cap. ``_iteration >= max_iterations`` catches
                # the finalize round, ``stopped`` one forced by a loop,
                # ``_tools_closed`` any forced answer (deadline and content
                # refusal included).
                recovery_tools = (
                    None
                    if _iteration >= max_iterations
                    or self._tool_loop.stopped
                    or getattr(self, "_tools_closed", False)
                    or getattr(agent, "context_limit_reached", False)
                    else agent.tools
                )
                recovery_kwargs = {
                    "model": getattr(agent.llm, "model_id", None) or agent.model_id,
                    "messages": messages,
                    "tools": recovery_tools,
                    **output_request(agent, recovery_tools),
                }
                # Forward the sampling params the primary got
                # (temperature, max_tokens, top_p, …). ``response_format``
                # / ``response_schema`` are intentionally NOT forwarded
                # — the structured_output gate above bails before we get
                # here. ``previous_response_id`` is Responses-chain state
                # and belongs to the failed turn, not a fresh recovery.
                llm_params = getattr(agent, "llm_params", None)
                if llm_params:
                    recovery_kwargs.update(llm_params)
                from docsgpt.activity.flags import check_stream

                check_stream(getattr(getattr(agent, "tool_executor", None), "message_id", None))
                recovery_response = agent.llm.gen_stream(**recovery_kwargs)
                self.llm_calls.append(build_stack_data(agent.llm))
                yield from self.handle_streaming(
                    agent,
                    recovery_response,
                    tools_dict,
                    messages,
                    _iteration=_iteration,
                    _answer_recovered=True,
                )
            return

        loop = self._tool_loop.record(round_calls)
        self._final_tool_round = (
            _iteration + 1 >= max_iterations
            or self._tool_loop.stopped
            or self._tools_closed
            or self._deadline_passed(agent)
        )
        # A loop that went on after the warning is not run a further time.
        tool_handler_gen = (
            self._skip_looping_calls(round_calls, messages)
            if loop == "stop"
            else self.handle_tool_calls(
                agent,
                round_calls,
                tools_dict,
                messages,
                reasoning_content=reasoning_buffer,
            )
        )
        before_round = messages
        while True:
            try:
                yield next(tool_handler_gen)
            except StopIteration as e:
                messages, pending_actions = e.value
                break
        self._round_tool_call_ids = self._new_tool_call_ids(before_round, messages)
        pause_reasoning = reasoning_buffer

        # The round's question cards were blocked: the turn ends on the block,
        # as a blocked answer does.
        questions_block = self._take_questions_block(agent)
        if questions_block is not None:
            yield questions_block
            return

        # If tools need approval or client execution, pause the loop
        if pending_actions:
            agent._pending_continuation = {
                "messages": without_pages(agent, messages),
                "pending_tool_calls": pending_actions,
                "tools_dict": tools_dict,
                "reasoning_content": pause_reasoning,
            }
            yield {
                "type": "tool_calls_pending",
                "data": {"pending_tool_calls": [ask_user.client_pending_call(c) for c in pending_actions]},
            }
            return

        next_iteration = _iteration + 1
        cap_reached = next_iteration >= max_iterations or self._tool_loop.stopped
        limit_reached = bool(getattr(agent, "context_limit_reached", False))
        deadline_reached = not (cap_reached or limit_reached) and self._deadline_passed(agent)
        search_limited = self._search_limit_hit(agent) and not self._tools_closed

        # Each note is injected as a USER turn, not a trailing system message:
        # Cloudflare's qwen (vLLM-style template) 400s any request whose
        # system message is not at position 0 ("System message must be at
        # the beginning", prod 2026-08-18) — the finalize turn killed the
        # primary and the answer came from the fallback. Probed 2026-08-20:
        # qwen accepts the identical text as a user turn. ``tools=None``
        # below enforces the forced answer regardless of role.
        if limit_reached:
            messages.append({"role": "user", "content": _CONTEXT_LIMIT_NOTE})
            logger.info("Context limit reached - instructing agent to wrap up")
        elif cap_reached:
            if loop != "stop":
                logger.warning(
                    "agent tool loop hit cap (%d); forcing finalize",
                    max_iterations,
                )
            messages.append(
                {"role": "user", "content": _LOOP_STOP_INSTRUCTION if loop == "stop" else _FINALIZE_INSTRUCTION},
            )
        elif deadline_reached:
            logger.warning(
                "agent turn deadline (%ds) reached after %d tool round(s); forcing finalize",
                _turn_deadline_seconds(agent),
                next_iteration,
            )
            messages.append({"role": "user", "content": _DEADLINE_NOTE})
        elif search_limited:
            messages.append({"role": "user", "content": _SEARCH_LIMIT_NOTE})
        elif loop == "warn" and not self._tools_closed:
            messages.append({"role": "user", "content": _LOOP_WARNING})
        if cap_reached or limit_reached or deadline_reached or search_limited:
            self._tools_closed = True
        if self._tools_closed:
            self._cut_replayed_refs(messages)

        # Hard pre-send gate: tool results appended this round may have
        # pushed the payload past the model's window — shrink or refuse
        # BEFORE the usage decorators run (a rejected dispatch would still
        # bill its full estimated prompt).
        enforce = getattr(agent, "_enforce_context_window", None)
        if callable(enforce):
            messages = enforce(messages)

        # See note above on agent.model_id vs llm.model_id.
        from docsgpt.activity.flags import check_stream

        check_stream(getattr(getattr(agent, "tool_executor", None), "message_id", None))
        tools = None if self._tools_closed else agent.tools
        response = agent.llm.gen_stream(
            model=getattr(agent.llm, "model_id", None) or agent.model_id,
            messages=messages,
            tools=tools,
            **output_request(agent, tools),
        )
        self.llm_calls.append(build_stack_data(agent.llm))

        yield from self.handle_streaming(
            agent, response, tools_dict, messages,
            _iteration=next_iteration,
            # Carry the recovery guard through tool-loop recursion so a
            # re-send that emitted tool_calls and then reasons-only-stops
            # doesn't trigger a second re-send — the bound is per outer
            # stream, not per tool round.
            _answer_recovered=_answer_recovered,
        )

    def _answer_without_tools(
        self,
        agent: Any,
        tools_dict: Dict,
        messages: List[Dict],
        iteration: int,
        answer_recovered: bool,
    ) -> Generator:
        """Stream the turn's answer from ``messages`` with no tools offered.

        Used once the provider refused a tool round's results and
        ``_withhold_refused_round`` replaced them.

        Args:
            agent: The agent running the turn.
            tools_dict: The turn's tools.
            messages: The messages with the refused results withheld.
            iteration: The tool round the refused call followed.
            answer_recovered: The reasoning-only recovery already ran this turn.

        Yields:
            What ``handle_streaming`` yields for the answer.
        """
        enforce = getattr(agent, "_enforce_context_window", None)
        if callable(enforce):
            messages = enforce(messages)
        from docsgpt.activity.flags import check_stream

        check_stream(getattr(getattr(agent, "tool_executor", None), "message_id", None))
        response = agent.llm.gen_stream(
            model=getattr(agent.llm, "model_id", None) or agent.model_id,
            messages=messages,
            tools=None,
        )
        self.llm_calls.append(build_stack_data(agent.llm))
        yield from self.handle_streaming(
            agent, response, tools_dict, messages,
            _iteration=iteration,
            _answer_recovered=answer_recovered,
        )

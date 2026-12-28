"""Tool results too large for the context, stored whole and read back by ref with ``query_tool_result``."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import secrets
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple, Union

import regex

from docsgpt.core.settings import settings

if TYPE_CHECKING:
    from docsgpt.storage.base import BaseStorage

logger = logging.getLogger(__name__)

ROOT = "tool_results"
FORMAT_JSON = "json"
FORMAT_TEXT = "text"
_REF_RE = re.compile(r"^res-(\d{8})-([0-9a-f]{12})$")
_REF_IN_TEXT = re.compile(r"(?<![\w-])res-\d{8}-[0-9a-f]{12}(?![\w-])")
# Days before the retention cutoff the sweep still looks at, so a sweep that did not run for a while catches up.
SWEEP_LOOKBACK_DAYS = 90
# Largest page a query returns, in tokens (also kept under TOOL_RESULT_MAX_TOKENS).
QUERY_PAGE_TOKENS = 8000
DEFAULT_TEXT_LINES = 200
MAX_LIMIT = 1000
_MAX_KEYS_SHOWN = 30
_MAX_LINE_CHARS = 2000
_MAX_KEY_CHARS = 80
SHAPE_MAX_CHARS = 2000
_MIN_SHAPE_CHARS = 200
_MIN_PREVIEW_CHARS = 200
# A ``pattern`` is model-written: bounded in length, in the text one search reads, and in time.
PATTERN_MAX_CHARS = 200
MATCH_MAX_CHARS = 100_000
# Serialized bytes of parsed results one executor keeps in memory for its turn.
CACHE_MAX_BYTES = 8_000_000
REGEX_TIMEOUT_SECONDS = 0.05
PATTERN_BUDGET_SECONDS = 2.0
_TURN_PREFIX = "turn:"


@dataclass
class StoredResult:
    """A stored tool result as ``query_tool_result`` reads it."""

    ref: str
    format: str
    data: Any
    tool: str = ""


@dataclass
class Offloaded:
    """A result that was stored: its ref and the text the model gets in its place."""

    ref: str
    text: str


def is_ref(value: Any) -> bool:
    """Whether ``value`` has the form of a stored result's ref."""
    return isinstance(value, str) and _REF_RE.match(value) is not None


def reader_enabled() -> bool:
    """Whether stored results can be read independently of the write budget."""
    return bool(getattr(settings, "TOOL_RESULT_REFS_ENABLED", True))


def enabled(max_tokens: Optional[int] = None) -> bool:
    """Whether large results are stored by reference rather than cut.

    Args:
        max_tokens: An explicit per-call budget. A positive one keeps offloading
            available even when the global cap is off; otherwise the global cap
            decides, as before.
    """
    if not reader_enabled():
        return False
    if isinstance(max_tokens, int) and not isinstance(max_tokens, bool) and max_tokens > 0:
        return True
    return int(settings.TOOL_RESULT_MAX_TOKENS or 0) > 0


def result_scope(executor: Any) -> Optional[Tuple[str, str]]:
    """``(user, scope)`` a result is stored under: the conversation, else the run, else this executor's turn."""
    if executor is None:
        return None
    user = getattr(executor, "user", None)
    if user is not None and not isinstance(user, str):
        return None
    user = user or "local"
    for attr in ("conversation_id", "workflow_run_id", "run_scope_id", "journal_scope"):
        value = getattr(executor, attr, None)
        if isinstance(value, (str, uuid.UUID)) and str(value):
            return user, f"{attr}:{value}"
    # A turn with no conversation or run keeps its results in memory for the turn: a ``persist: false``
    # request, or a stateless ``/v1`` call without a conversation id.
    scope = getattr(executor, "_result_ref_scope", None)
    if not scope:
        scope = f"{_TURN_PREFIX}{uuid.uuid4().hex}"
        try:
            executor._result_ref_scope = scope
        except AttributeError:
            return None
    return user, scope


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def _path(day: str, token: str, scope: Tuple[str, str]) -> str:
    user, parent = scope
    return f"{ROOT}/{day}/{_digest(user)}/{_digest(parent)}/{token}.json"


def _storage() -> "BaseStorage":
    from docsgpt.storage.storage_creator import StorageCreator

    return StorageCreator.get_storage()


def _normalize(value: Any) -> Tuple[str, Any]:
    """``(format, data)``: structured values (and JSON text) as plain JSON, anything else as text."""
    from docsgpt.storage.db.serialization import PGNativeJSONEncoder

    if isinstance(value, (dict, list, tuple)):
        try:
            return FORMAT_JSON, json.loads(json.dumps(value, cls=PGNativeJSONEncoder))
        except (TypeError, ValueError):
            return FORMAT_TEXT, str(value)
    text = value if isinstance(value, str) else str(value)
    stripped = text.strip()
    if stripped[:1] in ("{", "["):
        try:
            parsed = json.loads(stripped)
        except ValueError:
            parsed = None
        if isinstance(parsed, (dict, list)):
            return FORMAT_JSON, parsed
    return FORMAT_TEXT, text


def _json_value(text: str) -> Optional[Union[Dict[str, Any], List[Any]]]:
    """``text`` parsed when it is a JSON object or array, else None."""
    stripped = text.strip()
    if stripped[:1] not in ("{", "["):
        return None
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


def _mcp_texts(value: Any) -> Optional[List[str]]:
    """The texts of an MCP ``{"content": [...], "isError": false}`` result, or None for any other value."""
    if not isinstance(value, dict) or set(value) != {"content", "isError"} or value.get("isError") is not False:
        return None
    content = value.get("content")
    if not isinstance(content, list) or not content:
        return None
    texts = [block.get("text") for block in content if isinstance(block, dict) and block.get("type") == "text"]
    if len(texts) != len(content) or not all(isinstance(text, str) for text in texts):
        return None
    return texts


def stored_value(value: Any, structured: Optional[Callable[[], Any]] = None) -> Any:
    """JSON text parsed; an MCP result as its JSON text, else ``structured()["value"]``, else its text(s)."""
    if isinstance(value, str):
        parsed = _json_value(value)
        if parsed is None:
            return value
        value = parsed
    if not isinstance(value, dict) or "content" not in value:
        return value
    texts = _mcp_texts(value)
    if texts is not None and len(texts) == 1:
        parsed = _json_value(texts[0])
        if parsed is not None:
            return parsed
    kept = structured() if callable(structured) and value.get("isError") is False else None
    if isinstance(kept, dict) and "value" in kept:
        return kept["value"]
    if texts is None:
        return value
    if len(texts) == 1:
        return texts[0]
    parsed_texts = [_json_value(text) for text in texts]
    return [text if parsed is None else parsed for text, parsed in zip(texts, parsed_texts)]


class _ResultCache:
    """Parsed results of one turn by (scope, ref), bounded by serialized bytes; turn-only ones are never evicted."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self.entries: "OrderedDict[Tuple[Tuple[str, str], str], Tuple[StoredResult, int, bool]]" = OrderedDict()
        self.total = 0
        self.pinned = 0

    def get(self, scope: Tuple[str, str], ref: str) -> Optional[StoredResult]:
        entry = self.entries.get((scope, ref))
        if entry is None:
            return None
        self.entries.move_to_end((scope, ref))
        return entry[0]

    def put(self, scope: Tuple[str, str], stored: StoredResult, size: int, *, pinned: bool) -> bool:
        """Keep ``stored``, evicting the least recently used reloadable entries; False when a pinned one won't fit."""
        if pinned and self.pinned + size > self.max_bytes:
            return False
        key = (scope, stored.ref)
        if key in self.entries:
            self._drop(key)
        self.entries[key] = (stored, size, pinned)
        self.total += size
        self.pinned += size if pinned else 0
        for old in [k for k, (_s, _n, held) in self.entries.items() if not held]:
            if self.total <= self.max_bytes:
                break
            self._drop(old)
        return True

    def _drop(self, key: Tuple[Tuple[str, str], str]) -> None:
        _stored, size, pinned = self.entries.pop(key)
        self.total -= size
        self.pinned -= size if pinned else 0


def _cache(executor: Any) -> _ResultCache:
    """The executor's result cache for this turn."""
    cache = getattr(executor, "_result_ref_cache", None)
    if not isinstance(cache, _ResultCache):
        cache = _ResultCache(CACHE_MAX_BYTES)
        executor._result_ref_cache = cache
    return cache


def store_result(value: Any, *, executor: Any, tool: str = "") -> Optional[StoredResult]:
    """Save ``value`` for the executor's user and scope, in memory for a turn-only scope; None when it can't."""
    scope = result_scope(executor)
    if scope is None:
        return None
    fmt, data = _normalize(value)
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    token = secrets.token_hex(6)
    stored = StoredResult(ref=f"res-{day}-{token}", format=fmt, data=data, tool=tool)
    payload = json.dumps({"format": fmt, "tool": tool, "data": data}, ensure_ascii=False).encode("utf-8")
    if len(payload) > int(settings.TOOL_RESULT_REF_MAX_BYTES):
        logger.info("tool result of %s bytes is over TOOL_RESULT_REF_MAX_BYTES; cut instead", len(payload))
        return None
    if scope[1].startswith(_TURN_PREFIX):
        # Nothing to reload a turn-only result from: past the memory budget it is cut instead.
        if not _cache(executor).put(scope, stored, len(payload), pinned=True):
            logger.info("turn-only tool results are over the in-memory budget; cut instead")
            return None
        return stored
    try:
        _storage().save_file(io.BytesIO(payload), _path(day, token, scope))
    except Exception:
        logger.warning("storing a large tool result failed; cut instead", exc_info=True)
        return None
    _cache(executor).put(scope, stored, len(payload), pinned=False)
    return stored


def load_result(ref: Any, *, executor: Any) -> Optional[StoredResult]:
    """The result stored as ``ref`` for the executor's user and scope, or None."""
    match = _REF_RE.match(str(ref or "").strip())
    scope = result_scope(executor)
    if match is None or scope is None:
        return None
    cached = _cache(executor).get(scope, match.group(0))
    if cached is not None:
        return cached
    if scope[1].startswith(_TURN_PREFIX):
        return None
    day, token = match.groups()
    try:
        handle = _storage().get_file(_path(day, token, scope))
    except Exception:
        return None
    try:
        raw = handle.read()
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        logger.warning("stored tool result %s is unreadable", ref, exc_info=True)
        return None
    finally:
        close = getattr(handle, "close", None)
        if callable(close):
            close()
    if not isinstance(payload, dict) or payload.get("format") not in (FORMAT_JSON, FORMAT_TEXT):
        return None
    stored = StoredResult(
        ref=match.group(0), format=payload["format"], data=payload.get("data"), tool=str(payload.get("tool") or "")
    )
    _cache(executor).put(scope, stored, len(raw), pinned=False)
    return stored


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return f"array[{len(value)}]"
    if isinstance(value, dict):
        return f"object, {len(value)} keys"
    return type(value).__name__


def _key(key: Any) -> str:
    text = str(key)
    return text if len(text) <= _MAX_KEY_CHARS else text[:_MAX_KEY_CHARS] + "..."


def _keys_summary(obj: Dict[str, Any]) -> str:
    keys = list(obj.items())
    shown = ", ".join(f"{_key(key)} ({_type_name(value)})" for key, value in keys[:_MAX_KEYS_SHOWN])
    if len(keys) > _MAX_KEYS_SHOWN:
        shown += f", ... ({len(keys) - _MAX_KEYS_SHOWN} more)"
    return shown


def _array_summary(items: List[Any]) -> str:
    text = f"array of {len(items):,} items"
    if not items:
        return text
    first = items[0]
    if isinstance(first, dict):
        return f"{text}; first item is an object with keys: {_keys_summary(first)}"
    kinds = sorted({_type_name(item).split("[")[0].split("{")[0] for item in items[:100]})
    return f"{text} of {'/'.join(kinds)}"


def describe_shape(fmt: str, data: Any, max_chars: int = SHAPE_MAX_CHARS) -> str:
    """One line on what a stored result holds, for the model to write its query from, at most ``max_chars``."""
    shape = _shape(fmt, data)
    return shape if len(shape) <= max_chars else shape[:max_chars] + " ..."


def _shape(fmt: str, data: Any) -> str:
    if fmt == FORMAT_TEXT:
        text = data if isinstance(data, str) else str(data)
        return f"text, {len(text.splitlines()):,} lines, {len(text):,} characters"
    if isinstance(data, list):
        return f"JSON {_array_summary(data)}"
    if isinstance(data, dict):
        parts = []
        for key, value in list(data.items())[:_MAX_KEYS_SHOWN]:
            if isinstance(value, list):
                parts.append(f"{_key(key)} ({_array_summary(value)})")
            else:
                parts.append(f"{_key(key)} ({_type_name(value)})")
        more = f", ... ({len(data) - _MAX_KEYS_SHOWN} more)" if len(data) > _MAX_KEYS_SHOWN else ""
        return f"JSON object with {len(data)} keys: {'; '.join(parts)}{more}"
    return f"JSON {_type_name(data)}"


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _preview(fmt: str, data: Any, max_chars: int) -> str:
    if fmt == FORMAT_TEXT:
        text = data if isinstance(data, str) else str(data)
        return text[:max_chars] + ("\n..." if len(text) > max_chars else "")
    if isinstance(data, list):
        shown: List[str] = []
        used = 2
        for item in data:
            encoded = _dumps(item)
            if shown and used + len(encoded) + 1 > max_chars:
                break
            shown.append(encoded[:max_chars])
            used += len(shown[-1]) + 1
        rest = len(data) - len(shown)
        tail = f"\n(first {len(shown)} of {len(data):,} items)" if rest > 0 else ""
        return "[" + ",\n".join(shown) + "]" + tail
    encoded = _dumps(_shrink(data))
    return encoded[:max_chars] + (" ..." if len(encoded) > max_chars else "")


def _shrink(value: Any, depth: int = 0) -> Any:
    """``value`` with long lists cut to their first items, so an object's preview shows all its keys."""
    if isinstance(value, dict) and depth < 4:
        return {key: _shrink(item, depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        head = [_shrink(item, depth + 1) for item in value[:3]]
        return head + [f"... {len(value) - 3:,} more items"] if len(value) > 3 else head
    return value


def offload_result(
    value: Any,
    *,
    executor: Any,
    tool: str,
    tokens: int,
    text: str,
    max_tokens: Optional[int] = None,
    structured: Optional[Callable[[], Any]] = None,
) -> Optional[Offloaded]:
    """Store an over-limit result and return the ref text the model gets instead, or None to cut it.

    Args:
        value: The result the tool returned.
        executor: The turn's executor, which scopes storage and supplies secrets.
        tool: The action (or tool) name the result came from.
        tokens: The result's token count.
        text: Its text form, used to size the preview.
        max_tokens: The limit this result exceeded; the global one when omitted.
        structured: The result's structured content, when the tool supplied it.

    Returns:
        The ref text, or None when refs are off or the result could not be stored.
    """
    if not enabled(max_tokens) or result_scope(executor) is None:
        return None
    value = stored_value(value, structured)
    exposed = getattr(executor, "exposed_secrets", None)
    filled = getattr(executor, "secret_values", None)
    if callable(exposed) or isinstance(filled, dict):
        from docsgpt.monitors import secret_refs

        # Parsed JSON can hold a secret its text only had escaped, which the executor's redaction missed.
        try:
            secrets = {**(filled if isinstance(filled, dict) else {}), **(exposed() if callable(exposed) else {})}
            value = secret_refs.redact(value, secrets)
        except Exception:
            logger.warning("redacting a large tool result failed; cut instead", exc_info=True)
            return None
    stored = store_result(value, executor=executor, tool=tool)
    if stored is None:
        return None
    limit = int(max_tokens if max_tokens is not None else settings.TOOL_RESULT_MAX_TOKENS)
    chars_per_token = len(text) / tokens if tokens > 0 else 4
    preview_tokens = min(int(settings.TOOL_RESULT_PREVIEW_TOKENS), max(limit // 2, 1))
    head = (
        f"The result of {tool or 'this tool'} is too large for the context ({tokens:,} tokens; the limit is "
        f"{limit:,}), so it was stored whole as ref {stored.ref}."
    )
    message = _fitted_ref_text(stored, head, int(preview_tokens * chars_per_token), limit)
    return Offloaded(ref=stored.ref, text=message)


def _fitted_ref_text(stored: StoredResult, head: str, preview_chars: int, max_tokens: int) -> str:
    """Fit the message to the token limit, retaining a whole ref whenever possible."""
    text = ref_text(stored, head, preview_chars)
    if max_tokens <= 0:
        return text
    while _over(text, max_tokens) and preview_chars > 0:
        preview_chars = preview_chars // 2 if preview_chars > _MIN_PREVIEW_CHARS else 0
        text = ref_text(stored, head, preview_chars)
    for shape_chars in (_MIN_SHAPE_CHARS, 0):
        if not _over(text, max_tokens):
            break
        text = ref_text(stored, head, 0, shape_chars=shape_chars)
    if _count(text) <= max_tokens:
        return text
    # A very small cap may not fit the usual instructions, even with no
    # preview or shape. Prefer an actionable complete reference; never cut
    # the reference itself into an invalid handle. The full stored result
    # and its reference remain available to subsequent turns.
    for fallback in (
        f'query_tool_result(ref="{stored.ref}")',
        stored.ref,
        "Result stored.",
        "Stored",
        "...",
        "",
    ):
        if _count(fallback) <= max_tokens:
            return fallback
    return ""


def ref_text(stored: StoredResult, head: str, preview_chars: int, shape_chars: int = SHAPE_MAX_CHARS) -> str:
    """What the model gets for a stored result: ``head``, its shape, a preview and how to query it."""
    preview = (
        _preview(stored.format, stored.data, preview_chars) if preview_chars > 0 else "(left out to fit the limit)"
    )
    if stored.format == FORMAT_JSON:
        how = (
            f'Read it with query_tool_result(ref="{stored.ref}", expression=...) using a JMESPath expression, '
            'e.g. "length(@)", "[?status==\'open\'].id", "sort_by(@, &price)[-5:]", "data[0:20].{id: id, name: name}"; '
            "offset and limit page through a list."
        )
    else:
        how = (
            f'Read it with query_tool_result(ref="{stored.ref}"): offset and limit page through its lines, '
            "pattern keeps only the lines matching a regular expression."
        )
    shape = f"Shape: {describe_shape(stored.format, stored.data, shape_chars)}\n" if shape_chars > 0 else ""
    return f"{head}\n{shape}Preview:\n{preview}\n{how}"


def offload_job_result(
    value: Any,
    *,
    user: str,
    conversation_id: str,
    tool: str,
    max_chars: int,
    secrets: Optional[Mapping[str, str]] = None,
) -> Optional[Offloaded]:
    """Store a finished background job's whole result for its conversation; the text later turns get instead."""
    if not enabled() or not isinstance(user, str) or not user or not conversation_id:
        return None
    from docsgpt.monitors import secret_refs

    # Parsed JSON can hold a filled secret its text only had escaped (Go's ``\u0026``, a ``\/``), as in the turn.
    try:
        known = {**dict(secrets or {}), **secret_refs.exposed_values(user)}
        value = secret_refs.redact(stored_value(value), known)
    except Exception:
        logger.warning("redacting a background job's result failed; not stored", exc_info=True)
        return None
    owner = SimpleNamespace(user=user, conversation_id=str(conversation_id))
    stored = store_result(value, executor=owner, tool=tool)
    if stored is None:
        return None
    preview_chars = min(int(settings.TOOL_RESULT_PREVIEW_TOKENS) * 4, max(max_chars // 2, 200))
    head = f"The result of {tool or 'this job'} is too long to show here, so it was stored whole as ref {stored.ref}."
    return Offloaded(ref=stored.ref, text=ref_text(stored, head, preview_chars))


def _page_tokens() -> int:
    cap = int(settings.TOOL_RESULT_MAX_TOKENS or 0)
    return max(200, min(QUERY_PAGE_TOKENS, int(cap * 0.9))) if cap > 0 else QUERY_PAGE_TOKENS


def _count(text: str) -> int:
    from docsgpt.utils import num_tokens_from_string

    return num_tokens_from_string(text)


def _over(text: str, budget: int) -> bool:
    """Whether ``text`` is over ``budget`` tokens; a text far over it is not tokenized."""
    return len(text) > budget * 4 or _count(text) > budget


def _int_arg(value: Any, default: Optional[int], *, low: int, high: Optional[int] = None) -> Optional[int]:
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    number = max(low, number)
    return min(number, high) if high is not None else number


class _PatternTooSlow(Exception):
    """A ``pattern`` used up its time budget."""


class _Search:
    """A time-bounded, case-insensitive search that notes when a text was longer than it reads."""

    def __init__(self, compiled: "regex.Pattern") -> None:
        self.compiled = compiled
        self.deadline = time.monotonic() + PATTERN_BUDGET_SECONDS
        self.capped = False

    def __call__(self, text: str) -> bool:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise _PatternTooSlow()
        if len(text) > MATCH_MAX_CHARS:
            self.capped = True
        try:
            found = self.compiled.search(text[:MATCH_MAX_CHARS], timeout=min(REGEX_TIMEOUT_SECONDS, remaining))
        except TimeoutError:
            raise _PatternTooSlow() from None
        return found is not None


def _matcher(pattern: str) -> Union[_Search, str]:
    """A search for ``pattern``, or an error message."""
    if len(pattern) > PATTERN_MAX_CHARS:
        return f"Error: pattern is longer than {PATTERN_MAX_CHARS} characters; use a shorter one."
    try:
        compiled = regex.compile(pattern, regex.IGNORECASE)
    except regex.error:
        compiled = regex.compile(regex.escape(pattern), regex.IGNORECASE)
    return _Search(compiled)


_CAPPED_NOTE = (
    f"Some entries are longer than {MATCH_MAX_CHARS:,} characters; the pattern was matched against only their "
    f"first {MATCH_MAX_CHARS:,} characters, so a match further in was missed."
)
_CAPPED_JSON_HINT = " Use an expression to select fields."


_TOO_SLOW = "Error: the pattern took too long to match; use a simpler one (plain words work)."


def _fit(items: List[Any], budget: int) -> List[Any]:
    """The longest prefix of ``items`` whose JSON fits ``budget`` tokens (at least one item)."""
    if not items:
        return items
    taken: List[Any] = []
    used = 0
    # Four characters a token is a safe overestimate for the cut; the count below settles it.
    limit_chars = budget * 4
    for item in items:
        size = len(_dumps(item)) + 2
        if taken and used + size > limit_chars:
            break
        taken.append(item)
        used += size
    while len(taken) > 1 and _over(_dumps(taken), budget):
        taken = taken[: max(1, len(taken) * 3 // 4)]
    return taken


def _query_json(
    stored: StoredResult, expression: str, pattern: str, offset: int, limit: Optional[int]
) -> Any:
    import jmespath
    from jmespath.exceptions import JMESPathError

    value = stored.data
    if expression:
        try:
            value = jmespath.search(expression, stored.data)
        except JMESPathError as exc:
            return (
                f"Error: the JMESPath expression {expression!r} failed: {exc}. "
                f"The stored result is {describe_shape(stored.format, stored.data)}. "
                'Examples: "length(@)", "[0:10]", "[?price > `10`].name", "items[*].{id: id}".'
            )
    response: Dict[str, Any] = {"ref": stored.ref}
    if expression:
        response["expression"] = expression
    if value is None:
        response["result"] = None
        response["note"] = (
            "Nothing matched. The stored result is " + describe_shape(stored.format, stored.data) + "."
        )
        return response
    budget = _page_tokens()
    if isinstance(value, list):
        if pattern:
            search = _matcher(pattern)
            if isinstance(search, str):
                return search
            try:
                value = [item for item in value if search(item if isinstance(item, str) else _dumps(item))]
            except _PatternTooSlow:
                return _TOO_SLOW
            response["pattern"] = pattern
            if search.capped:
                response["pattern_note"] = _CAPPED_NOTE + _CAPPED_JSON_HINT
        window = value[offset: offset + limit] if limit is not None else value[offset:]
        page = _fit(window, budget)
        response.update({"total": len(value), "offset": offset, "count": len(page), "items": page})
        end = offset + len(page)
        if end < len(value):
            response["next_offset"] = end
        if len(page) == 1 and _over(_dumps(page), budget):
            encoded = _dumps(page[0])
            response["items"] = []
            response["truncated_item"] = encoded[: budget * 3] + " ..."
            response["note"] = "This item alone is over the page size; select fewer of its fields."
        return response
    if pattern:
        response["pattern_note"] = "pattern was not applied: it filters a list, and this value is not one."
    encoded = _dumps(value)
    if not _over(encoded, budget):
        response["result"] = value
        return response
    response["truncated_result"] = encoded[: budget * 3] + " ..."
    response["note"] = (
        f"This value is over the page size ({budget:,} tokens). Narrow the expression: select fewer fields, "
        "or a slice of a list (e.g. \"items[0:20]\"). Its shape: " + describe_shape(FORMAT_JSON, value)
    )
    return response


def _line_parts(numbered: List[Tuple[int, str]]) -> List[Tuple[str, str]]:
    """Each line as one entry, a line over ``_MAX_LINE_CHARS`` as several, so offset pages through all of it."""
    entries: List[Tuple[str, str]] = []
    for number, line in numbered:
        if len(line) <= _MAX_LINE_CHARS:
            entries.append((str(number), line))
            continue
        count = -(-len(line) // _MAX_LINE_CHARS)
        for part in range(count):
            start = part * _MAX_LINE_CHARS
            entries.append((f"{number} (part {part + 1}/{count})", line[start: start + _MAX_LINE_CHARS]))
    return entries


def _query_text(stored: StoredResult, pattern: str, offset: int, limit: Optional[int]) -> str:
    text = stored.data if isinstance(stored.data, str) else str(stored.data)
    lines = text.splitlines()
    numbered = list(enumerate(lines, start=1))
    if pattern:
        search = _matcher(pattern)
        if isinstance(search, str):
            return search
        try:
            numbered = [(number, line) for number, line in numbered if search(line)]
        except _PatternTooSlow:
            return _TOO_SLOW
        capped = search.capped
    else:
        capped = False
    limit = limit if limit is not None else DEFAULT_TEXT_LINES
    entries = _line_parts(numbered)
    window = entries[offset: offset + limit]
    budget_chars = _page_tokens() * 3
    shown: List[str] = []
    used = 0
    for number, line in window:
        entry = f"{number}: {line}"
        if shown and used + len(entry) + 1 > budget_chars:
            break
        shown.append(entry)
        used += len(entry) + 1
    total = len(entries)
    label = f"{len(numbered):,} lines matching {pattern!r} of {len(lines):,}" if pattern else f"{len(numbered):,} lines"
    if total != len(numbered):
        label = f"{total:,} entries from {label}, lines over {_MAX_LINE_CHARS:,} characters split into parts"
    note = f"\n[{_CAPPED_NOTE}]" if capped else ""
    if not shown:
        return f"[{stored.ref}: {label}; nothing at offset {offset}.]{note}"
    end = offset + len(shown)
    header = f"[{stored.ref}: entries {offset + 1}-{end} of {label}; each line starts with its line number.]"
    footer = f"\n[More: call again with offset={end}.]" if end < total else ""
    return header + "\n" + "\n".join(shown) + footer + note


def query_stored(
    stored: StoredResult,
    *,
    expression: Any = None,
    pattern: Any = None,
    offset: Any = None,
    limit: Any = None,
) -> Any:
    """Read part of a stored result: JMESPath and pages for JSON, pages and a line filter for text."""
    expression = str(expression or "").strip()
    pattern = str(pattern or "")
    offset = _int_arg(offset, 0, low=0)
    limit = _int_arg(limit, None, low=1, high=MAX_LIMIT)
    if stored.format == FORMAT_JSON:
        return _query_json(stored, expression, pattern, offset, limit)
    if expression:
        return (
            f"Error: {stored.ref} is text, not JSON, so it takes no expression. "
            f"Use offset and limit to page through its lines and pattern to filter them "
            f"({describe_shape(stored.format, stored.data)})."
        )
    return _query_text(stored, pattern, offset, limit)


def history_has_refs(chat_history: Optional[Iterable[Any]]) -> bool:
    """Whether an earlier turn of the conversation stored a result the model may still read."""
    for turn in chat_history or []:
        if not isinstance(turn, dict):
            continue
        for call in turn.get("tool_calls") or []:
            if isinstance(call, dict) and call.get("result_ref"):
                return True
    return False


def text_has_ref(text: Any) -> bool:
    """Whether ``text`` names a stored result's ref, as a finished job's event does."""
    return isinstance(text, str) and bool(_REF_IN_TEXT.search(text))


def sweep_expired(days: Optional[int] = None, *, today: Optional[datetime] = None) -> Dict[str, Any]:
    """Delete the stored results of days past the retention window."""
    retention = int(days if days is not None else settings.TOOL_RESULT_REF_RETENTION_DAYS)
    now = today or datetime.now(timezone.utc)
    storage = _storage()
    deleted = 0
    for back in range(retention + 1, retention + 1 + SWEEP_LOOKBACK_DAYS):
        day = (now - timedelta(days=back)).strftime("%Y%m%d")
        try:
            if storage.remove_directory(f"{ROOT}/{day}"):
                deleted += 1
        except Exception:
            logger.warning("deleting stored tool results of %s failed", day, exc_info=True)
    return {"deleted_days": deleted, "retention_days": retention}

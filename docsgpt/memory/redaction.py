"""Credentials never reach the memory writers' queue, their model or a memory.

What is captured from a conversation is masked with :func:`redact` before it is stored (a tool call's fields first with
:func:`mask_fields`, by their names), and so are the memory files a model is shown. A proposed memory that still holds
a credential (:func:`has_secret`) is dropped. All lean towards masking too much: a masked harmless word costs
little, a remembered password a lot.
"""

from __future__ import annotations

import json
import re
from typing import Any

from docsgpt.guardrails.checks.patterns import SECRET_PATTERNS

MASK = "[REDACTED]"

_PASS = r"passwords?|passwd|pwd|passphrase|passcode|pin(?:\s+code)?"
_KEY = (
    r"secrets?(?:[\s_-]*key)?|api[\s_-]*(?:key|token|secret)s?|private[\s_-]*key|"
    r"(?:access|auth|bearer|refresh|session|client)[\s_-]*(?:key|token|secret)s?|tokens?|credentials?"
)
_VALUE = r"(?P<value>[^\s\"'`,;]{4,})"
#: A quote as text shows it: JSON inside JSON has backslashes before it.
_QUOTE = r"\\{0,8}[\"'`]"
_ASSIGNMENT = rf"(?i)(?:(?P<pass>{_PASS})|{_KEY})(?:{_QUOTE})?\s*[:=]\s*"
#: ``DB_PASSWORD=...``, ``"token": "..."``: an assignment.
_ASSIGNED = re.compile(rf"{_ASSIGNMENT}(?:{_QUOTE})?{_VALUE}")
#: The same in quotes, up to the closing one: the value may hold spaces and commas.
_QUOTED = re.compile(rf"{_ASSIGNMENT}(?P<open>{_QUOTE})(?P<value>(?!(?P=open))[^\n]{{1,256}}?)(?<!\\)(?P=open)")
#: ``--password ...``: a command's option.
_OPTION = re.compile(
    rf"(?i)(?<!\S)--(?:[a-z0-9]{{1,32}}[-_]){{0,4}}(?:(?P<pass>{_PASS})|{_KEY})\s+(?P<quote>[\"'`])?{_VALUE}"
)
#: "my password is hunter2": a sentence.
_STATED = re.compile(
    rf"(?i)\b(?:(?P<pass>{_PASS})|{_KEY})\b[^.\n:=]{{0,30}}?\b(?:is|was|are|to|as)\s+"
    r"(?:now\s+|(?:re)?(?:set|changed|updated)\s+to\s+)?"
    rf"(?P<quote>[\"'`])?{_VALUE}"
)
#: "password for the VPN: hunter2": a label with words between.
_LABELLED = re.compile(rf"(?i)\b(?:{_PASS})\b[^.\n:=]{{1,30}}:\s{{0,8}}(?![a-z]{{2,8}}://){_VALUE}")
# Anchored on "://" and bounded: a pattern that starts at every word of a long text is quadratic.
_URL_LOGIN = re.compile(r"://[^\s/:@]{0,256}:(?P<value>[^\s/@]{1,1024})@")
_HEADER = re.compile(r"(?i)\b(?:bearer|basic)\s+(?P<value>[A-Za-z0-9._~+/=-]{12,})")
_AUTHORIZATION = re.compile(
    rf"(?i)\bauthorization(?:{_QUOTE})?\s*[:=]\s*(?:{_QUOTE})?(?:[a-z][\w-]{{1,30}}\s+)?"
    r"(?P<value>[^\s\"'`,;]{8,})"
)
_COOKIE = re.compile(
    rf"(?i)\bcookie(?:{_QUOTE})?\s*[:=]\s*(?:{_QUOTE})?(?P<value>[^\s=;\"'`]{{1,256}}=[^\n\"'`]{{1,4096}})"
)

#: A field whose whole value is a credential, by its name.
_FIELD = re.compile(rf"(?i)(?:(?P<pass>{_PASS})|{_KEY}|authorization|cookies?)$")
#: Levels of nested fields that are looked into.
_FIELD_DEPTH = 20

#: Characters of the longest private key that is masked whole.
KEY_CHARS = 8_400
#: As ``SECRET_PATTERNS["PRIVATE_KEY"]``, but a key that lost its end is masked too, and a run of headers is linear.
_PRIVATE_KEY = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
    r"(?:(?:(?!-----)[\s\S]){0,8192}-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
    r"|(?:(?:\s|\\+[nr])+[A-Za-z0-9+/=]{16,})*)"
)
_PATTERNS = [*(p for name, p in SECRET_PATTERNS.items() if name != "PRIVATE_KEY"), _PRIVATE_KEY]

#: What a sentence says about a password without giving it.
_ABOUT = frozenset(
    "always being changed complex correct different disabled empty enabled encrypted expired forgotten generated "
    "handled hashed hidden incorrect invalid kept long lost managed missing needed never optional protected "
    "required reset rotated same saved secure sent shared short still stored strong that their them this unique "
    "used very visible weak wrong your".split()
)


def _unlike_a_word(value: str) -> bool:
    """Whether a value has a digit, or a symbol or capital inside it."""
    return (
        any(c.isdigit() for c in value) or bool(re.search(r"[^\w-]", value)) or bool(re.search(r"[a-z][A-Z]", value))
    )


def _is_secret(match: re.Match, *, stated: bool) -> bool:
    """Whether the value next to a credential's name is one, and not a word about it or a plain count."""
    value = match.group("value").strip(".,!?)(")
    if not value or MASK.startswith(match.group("value")[:len(MASK)]):
        return False
    is_password = match.group("pass") is not None
    if value.isdigit():
        # "max tokens: 4096"
        return is_password
    if not stated or match.group("quote"):
        return True
    return _unlike_a_word(value) or (is_password and value.casefold() not in _ABOUT)


def _spans(text: str) -> list[tuple[int, int]]:
    spans = [
        match.span(1) if pattern.groups and match.group(1) else match.span()
        for pattern in _PATTERNS for match in pattern.finditer(text)
    ]
    for pattern in (_ASSIGNED, _QUOTED):
        spans.extend(m.span("value") for m in pattern.finditer(text) if _is_secret(m, stated=False))
    for pattern in (_STATED, _OPTION):
        spans.extend(m.span("value") for m in pattern.finditer(text) if _is_secret(m, stated=True))
    for pattern in (_AUTHORIZATION, _LABELLED):
        spans.extend(
            m.span("value") for m in pattern.finditer(text) if _unlike_a_word(m.group("value").strip(".,!?)("))
        )
    for pattern in (_URL_LOGIN, _HEADER, _COOKIE):
        spans.extend(m.span("value") for m in pattern.finditer(text) if m.group("value") != MASK)
    return spans


def redact(text: str) -> str:
    """``text`` with every credential in it replaced by :data:`MASK`."""
    out, end = [], 0
    for start, stop in sorted(_spans(text)):
        if start >= end:
            out.append(text[end:start] + MASK)
        end = max(end, stop)
    return "".join(out) + text[end:]


def mask_fields(value: Any, _depth: int = 0) -> Any:
    """``value`` with the fields named like a credential masked whole, in JSON kept as text too.

    By name alone, whatever the value looks like. The rest of the text still
    needs :func:`redact`.

    Args:
        value: A tool call's arguments or result.

    Returns:
        The same, or a masked copy.
    """
    if _depth > _FIELD_DEPTH:
        return value
    if isinstance(value, dict):
        named = value.get("name", value.get("key"))
        # {"name": "X-Api-Key", "value": "..."}
        pair = _FIELD.search(named) if isinstance(named, str) else None
        return {
            key: _masked(item, match["pass"] is not None)
            if (match := _FIELD.search(str(key)) or (pair if key == "value" else None))
            else mask_fields(item, _depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [mask_fields(item, _depth + 1) for item in value]
    if isinstance(value, str) and value.lstrip()[:1] in ("{", "["):
        try:
            parsed = json.loads(value)
            masked = mask_fields(parsed, _depth + 1)
            return value if masked == parsed else json.dumps(masked, ensure_ascii=False)
        except (ValueError, RecursionError):
            return value
    return value


def _masked(value: Any, is_password: bool) -> Any:
    """A credential field's value with every text in it masked; a number only when it is a password."""
    if isinstance(value, dict):
        return {key: _masked(item, is_password) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_masked(item, is_password) for item in value]
    if isinstance(value, bool) or value is None or value == "":
        return value
    return MASK if is_password or not isinstance(value, (int, float)) else value


def has_secret(text: str) -> bool:
    """Whether ``text`` holds a credential, or the mask of one: neither is worth remembering."""
    return MASK in text or bool(_spans(text))

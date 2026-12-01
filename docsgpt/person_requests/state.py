"""What an answer puts in the run's state, and the checks on the values a person fills in.

An Ask a Person step's result lands under its ``output_variable`` and under
``node_<id>_output``, like every node's:

* answered: ``{answer: <label>, answer_id: <handle>, comment, by: <name>, by_id, at, <field key>: <value>…}``;
* no answer in time: ``{answer: None, answer_id: "no_answer", expired: True}``.

A field key never collides with those names: the builder's save refuses it
(``ASK_PERSON_RESERVED_KEYS``).
"""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Optional

from docsgpt.agents.workflows.schemas import NO_ANSWER_HANDLE

#: Longest value a text field keeps, and a long text field.
TEXT_MAX_CHARS = 1000
LONG_TEXT_MAX_CHARS = 10000

#: Longest comment kept with an answer.
COMMENT_MAX_CHARS = 4000


def deadline_passed(request: dict, moment: datetime) -> bool:
    """Whether a request's deadline is at or before ``moment``; an unreadable deadline counts as passed.

    Args:
        request: The ``person_requests`` row (its ``deadline``: a datetime, or ISO text from JSON).
        moment: The time to compare with (timezone-aware).

    Returns:
        bool: True when it may no longer be answered or cancelled.
    """
    deadline = request.get("deadline")
    if isinstance(deadline, str):
        try:
            deadline = datetime.fromisoformat(deadline)
        except ValueError:
            return True
    if not isinstance(deadline, datetime):
        return True
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return deadline <= moment


def answer_label(request: dict, handle: Optional[str]) -> Optional[str]:
    """The label of the answer with ``handle``, or None."""
    for answer in request.get("answers") or []:
        if isinstance(answer, dict) and answer.get("sourceHandle") == handle:
            return answer.get("label")
    return None


def answer_ref(request: dict, handle: Optional[str]) -> Optional[dict]:
    """The chosen answer as the API shows it, or None while nobody answered.

    Answers are free labels, so the app cannot tell a yes from a no; its rule
    is that the step's first answer is the positive one (the panel draws it as
    the primary button, History as a success badge). ``is_first`` carries that.

    Args:
        request: The ``person_requests`` row (its ``answers``).
        handle: The chosen answer's ``sourceHandle``.

    Returns:
        ``{id, label, is_first}``, or None when ``handle`` is empty.
    """
    if not handle:
        return None
    answers = [a for a in request.get("answers") or [] if isinstance(a, dict)]
    return {
        "id": handle,
        "label": answer_label(request, handle),
        "is_first": bool(answers) and answers[0].get("sourceHandle") == handle,
    }


def answer_output(request: dict, by_label: str) -> dict:
    """The state an answered request leaves under the step's ``output_variable``.

    Args:
        request: The answered ``person_requests`` row.
        by_label: How the person who answered is named (their email, else their id).

    Returns:
        dict: ``{answer, answer_id, comment, by, by_id, at, <field key>…}``.
    """
    out: dict[str, Any] = {
        "answer": answer_label(request, request.get("answer")),
        "answer_id": request.get("answer"),
        "comment": request.get("comment") or "",
        "by": by_label,
        "by_id": request.get("answered_by"),
        "at": request.get("answered_at"),
    }
    values = request.get("field_values") or {}
    for spec in request.get("fields") or []:
        key = spec.get("key") if isinstance(spec, dict) else None
        if key:
            out[key] = values.get(key)
    return out


def no_answer_output() -> dict:
    """The state a request that expired leaves: the run follows ``no_answer``."""
    return {"answer": None, "answer_id": NO_ANSWER_HANDLE, "expired": True}


#: A typed number: digits, with one decimal comma or point (``frontend/src/personRequests/answerForm.tsx`` has
#: the same rule, Unicode digits and ``str.strip`` included, and shows what a value is read as; change both and
#: their shared test cases together). No exponent, hex, ``inf`` or ``nan``.
_DECIMAL_RE = re.compile(r"^[+-]?(?:\d+(?:[.,]\d+)?|[.,]\d+)$")
#: One comma or point before exactly three digits reads as a thousands separator as readily as a decimal one.
_ONE_GROUP_RE = re.compile(r"^[+-]?[1-9]\d{0,2}[.,]\d{3}$")
#: Digits in groups of three, with an optional decimal part: thousands separators.
_GROUPED_RE = re.compile(r"^[+-]?[1-9]\d{0,2}(?:[.,]\d{3})+(?:[.,]\d+)?$")


class _ThousandsSeparator(ValueError):
    """A typed number that has, or may have, a thousands separator."""


def _ascii_digits(text: str) -> str:
    """``text`` with every Unicode decimal digit ("١", "１") as its ASCII digit, so the rules above see it as one."""
    return "".join(str(unicodedata.decimal(c)) if c.isdecimal() and not c.isascii() else c for c in text)


def _number(value: Any) -> Optional[float | int]:
    """A filled-in number, or None when it isn't one.

    A string takes a decimal comma or point. One that has a thousands separator ("1,000", "1.000", "1.000,50") raises
    rather than being read as a smaller number, in any script's digits ("١,٠٠٠" too).

    Raises:
        _ThousandsSeparator: The string has, or may have, a thousands separator.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = value
    else:
        text = _ascii_digits(str(value).strip())
        if not _DECIMAL_RE.match(text):
            if _GROUPED_RE.match(text):
                raise _ThousandsSeparator(text)
            return None
        if _ONE_GROUP_RE.match(text):
            raise _ThousandsSeparator(text)
        number = float(text.replace(",", "."))
    if isinstance(number, float):
        if not math.isfinite(number):
            return None
        if number.is_integer():
            return int(number)
    return number


def clean_field_values(fields: list, raw: Any) -> tuple[dict, list[str]]:
    """Check what a person filled in against the request's fields.

    A field left out (or blank) takes its default (``fields[].default``, rendered when the request was made);
    no field is required. ``number`` parses to an int or a float, ``choice`` must be one of its options,
    text is trimmed and capped.

    Args:
        fields: The request's ``fields``.
        raw: The ``field_values`` sent (an object, or None).

    Returns:
        ``(values, errors)``: ``{key: value}`` for every field, and one message per problem (empty when the
        values may be stored).
    """
    errors: list[str] = []
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return {}, ["field_values must be an object"]
    specs = {spec["key"]: spec for spec in fields or [] if isinstance(spec, dict) and spec.get("key")}
    for key in raw:
        if key not in specs:
            errors.append(f"Unknown field: {key}")
    values: dict[str, Any] = {}
    for key, spec in specs.items():
        value = raw.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            value = spec.get("default")
        label = spec.get("label") or key
        kind = spec.get("type") or "text"
        if value is None or (isinstance(value, str) and not value.strip()):
            values[key] = None
        elif kind == "number":
            try:
                number = _number(value)
            except _ThousandsSeparator:
                number = None
                errors.append(f"{label} must be a number without thousands separators")
            else:
                if number is None:
                    errors.append(f"{label} must be a number")
            values[key] = number
        elif kind == "choice":
            options = [o for o in spec.get("options") or [] if isinstance(o, str)]
            if str(value) not in options:
                errors.append(f"{label} must be one of: {', '.join(options)}")
            values[key] = str(value)
        else:
            cap = LONG_TEXT_MAX_CHARS if kind == "long_text" else TEXT_MAX_CHARS
            text = str(value).strip()
            if len(text) > cap:
                errors.append(f"{label} is longer than {cap} characters")
            values[key] = text
    return values, errors

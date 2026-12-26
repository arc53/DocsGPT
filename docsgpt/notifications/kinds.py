"""Notification kinds: what happened, and how a notification about it reads.

``notify_user`` takes a ``kind``: a continuation turn passes the source of
the event that woke it (``job``, ``lost``, ``monitor``, ``trigger``,
``approval``, and the monitor notices ``monitor_paused`` and
``monitor_expired``), a one-time scheduled run that answered in its
conversation passes ``schedule``, a recurring schedule that paused itself
after repeated failures passes ``schedule_paused`` (``schedule_failed`` for
its first failure, when that is switched on), and the weekly docs-gap digest
passes ``docs_gaps``, and a team's admins hear ``payer_left`` when removing
or demoting a member pauses the schedules or outside access that member paid
for, and a source's owner hears ``source_paused``, ``source_partial`` and
``source_ocr_skipped`` once each time its sync pauses itself, it first
becomes partly indexed, or OCR is first skipped on it in a quota period
(``docsgpt/parser/sync_health.py``), and a chat turn that paused for the
user passes ``tool_approval`` (a tool call to approve) or ``question`` (the
assistant's questions; see :mod:`docsgpt.notifications.paused_turn`), and the
people a run asks get ``request`` (``docsgpt.person_requests.notices``), whose
starter, when the run has no chat, hears ``request_answered`` or
``request_expired`` once it is settled, and ``workflow_stopped`` when the run
could not go on after the answer, or (a run with no chat) went on and failed
at a later step (``docsgpt.person_requests.resume``); another caller may pass
its own word. A known kind gets
a fixed heading: the web app shows its translated heading on the toast
(``backgroundJobs.notify.title.<kind>``) and Web Push, which the server words
in English, leads with :data:`KIND_HEADINGS`. An unknown kind reads as the
caller's own title.
"""

from __future__ import annotations

import re
from typing import Dict, Optional, Tuple

#: The heading a push notification of each known kind leads with.
KIND_HEADINGS: Dict[str, str] = {
    "job": "Background job finished",
    "lost": "Background job interrupted",
    "monitor": "Monitor matched",
    "monitor_paused": "Monitor paused",
    "monitor_expired": "Monitor expired",
    "trigger": "Webhook received",
    "approval": "Approval received",
    "continuation": "Conversation continued",
    "schedule": "Scheduled task finished",
    "schedule_paused": "Scheduled task paused",
    "schedule_failed": "Scheduled task failed",
    "docs_gaps": "Weekly docs-gap summary",
    "insights_digest": "Weekly Insights summary",
    "payer_left": "Paused until someone takes over",
    "source_paused": "Source sync paused",
    "source_partial": "Source partly indexed",
    "source_ocr_skipped": "OCR skipped on a source",
    "tool_approval": "Tool approval needed",
    "question": "A question for you",
    "request": "Waiting for you",
    "request_answered": "Request answered",
    "request_expired": "Request expired",
    "workflow_stopped": "Workflow stopped",
}

#: The push title when there is neither a known kind nor a title.
FALLBACK_TITLE = "DocsGPT"

# The wake title names the job for the model ("run_code finished (job <uuid>)");
# the user needs no id.
_JOB_ID_SUFFIX = re.compile(r"\s*\(job [0-9a-fA-F-]{8,}\)")


# Markdown a notification can't show: removed (code, tables, rules) or reduced to its text.
_FENCE = re.compile(r"```[^\n]*\n?(.*?)(?:```|\Z)", re.S)

#: Characters of a code block's first line a preview keeps.
_FENCE_LINE_CHARS = 80


def _fence_line(match: "re.Match[str]") -> str:
    """A code block reduced to its first line ("printed: DONE: 5 rows …"), so the sentence around it still reads."""
    lines = [line.strip() for line in match.group(1).splitlines() if line.strip()]
    if not lines:
        return " "
    first = lines[0][:_FENCE_LINE_CHARS]
    more = len(lines) > 1 or len(lines[0]) > _FENCE_LINE_CHARS
    return f" {first}{' …' if more else ''} "
_TABLE_ROW = re.compile(r"^[ \t]*\|.*$", re.M)
_RULE = re.compile(r"^[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*$", re.M)
_HEADING = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]*", re.M)
_QUOTE = re.compile(r"^[ \t]{0,3}>[ \t]?", re.M)
_LIST = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]+", re.M)
_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_BOLD = re.compile(r"(\*\*|__)(.+?)\1", re.S)
_ITALIC = re.compile(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])")
_CODE = re.compile(r"`([^`]*)`")

#: Characters of an answer a notification shows.
PREVIEW_CHARS = 280


def plain_preview(text: Optional[str], limit: int = PREVIEW_CHARS) -> str:
    """An answer as a notification shows it: Markdown reduced to plain text, cut at a word boundary.

    A code block keeps its first line (with an ellipsis when there is more),
    so a sentence that leads into it ("the script printed:") still reads;
    table rows and rules are dropped; headings, quotes, list markers,
    emphasis, inline code and links keep only their text.

    Args:
        text: The answer (Markdown).
        limit: The longest string returned, the trailing ellipsis included.

    Returns:
        One line of plain text.
    """
    value = _FENCE.sub(_fence_line, str(text or ""))
    for pattern in (_TABLE_ROW, _RULE):
        value = pattern.sub(" ", value)
    for pattern in (_HEADING, _QUOTE, _LIST):
        value = pattern.sub("", value)
    value = _IMAGE.sub(r"\1", value)
    value = _LINK.sub(r"\1", value)
    value = _BOLD.sub(r"\2", value)
    value = _ITALIC.sub(r"\1", value)
    value = _CODE.sub(r"\1", value)
    value = " ".join(value.split())
    if len(value) <= limit:
        return value
    cut = value[: max(limit - 1, 0)]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:-") + "…"


def heading(kind: Optional[str]) -> Optional[str]:
    """The heading for a known kind, or None."""
    return KIND_HEADINGS.get(kind or "")


def user_title(title: Optional[str]) -> str:
    """A wake title as the user reads it: without the job id meant for the model.

    Args:
        title: The event's title.

    Returns:
        The title, trimmed, with any ``(job <id>)`` removed.
    """
    return " ".join(_JOB_ID_SUFFIX.sub("", str(title or "")).split())


def push_text(kind: Optional[str], title: str, body: str) -> Tuple[str, str]:
    """The title and body a Web Push notification shows.

    A known kind leads with its heading and moves the caller's title into the
    body ("Monitor matched" / "BTC below $50k: It is $49,800."); an unknown
    kind keeps the caller's title.

    Args:
        kind: The notification kind.
        title: The caller's one-line title.
        body: The caller's preview.

    Returns:
        ``(title, body)``, unbounded (the payload builder clips them).
    """
    title = user_title(title)
    body = (body or "").strip()
    known = heading(kind)
    if known is None:
        return title or FALLBACK_TITLE, body
    if title and body:
        return known, f"{title}: {body}"
    return known, title or body

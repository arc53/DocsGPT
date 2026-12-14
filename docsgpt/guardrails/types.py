"""Core value types for the guardrails subsystem."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple


class Stage(str, Enum):
    """Intervention points a control can be attached to."""

    INPUT = "input"
    RETRIEVAL = "retrieval"
    TOOL_RESULT = "tool_result"
    OUTPUT = "output"
    ATTACHMENT = "attachment"


class Action(str, Enum):
    """What happens when a control triggers."""

    FLAG = "flag"
    REDACT = "redact"
    BLOCK = "block"


# Higher is more restrictive: the floor keeps the stricter of two actions, and an outcome's ``at_most`` caps one.
ACTION_RANK = {
    Action.FLAG: 0,
    Action.REDACT: 1,
    Action.BLOCK: 2,
}


def capped(action: Action, at_most: Optional[Action]) -> Action:
    """``action``, lowered to ``at_most`` when that is less restrictive."""
    if at_most is not None and ACTION_RANK[at_most] < ACTION_RANK[action]:
        return at_most
    return action


ACTIONS_BY_STAGE = {
    Stage.INPUT: {Action.FLAG, Action.REDACT, Action.BLOCK},
    Stage.RETRIEVAL: {Action.FLAG, Action.REDACT, Action.BLOCK},
    Stage.TOOL_RESULT: {Action.FLAG, Action.REDACT, Action.BLOCK},
    Stage.OUTPUT: {Action.FLAG, Action.REDACT, Action.BLOCK},
    # A chat attachment is screened as a whole file: ``block`` withholds that
    # file, and there is nothing to redact it with.
    Stage.ATTACHMENT: {Action.FLAG, Action.BLOCK},
}

#: Stages whose text is a list of items (retrieved documents, attached files):
#: item-level checks score each item on its own, so ``block`` withholds one
#: item, and the whole-text pass over the joined items leaves them out.
ITEM_STAGES = frozenset({Stage.RETRIEVAL, Stage.ATTACHMENT})


@dataclass(frozen=True)
class Span:
    """A matched region of the scanned text."""

    start: int
    end: int
    label: str
    replacement: Optional[str] = None

    def masked_with(self) -> str:
        return self.replacement if self.replacement is not None else f"[{self.label}]"


@dataclass
class CheckOutcome:
    """What a single check reports about one piece of text.

    ``evaluated=False`` marks "we could not tell" (timeout, provider error,
    missing credentials) and is deliberately distinct from a clean pass — the
    engine routes it through the fail-open/fail-closed policy instead of
    treating it as safe.
    """

    triggered: bool = False
    evaluated: bool = True
    categories: List[str] = field(default_factory=list)
    spans: List[Span] = field(default_factory=list)
    score: Optional[float] = None
    detail: str = ""
    error: Optional[str] = None
    # The most restrictive action this outcome may carry, whatever the
    # control is set to: one control can then record a low-confidence band
    # it never enforces.
    at_most: Optional[Action] = None

    @classmethod
    def clean(cls) -> "CheckOutcome":
        return cls()

    @classmethod
    def not_evaluated(cls, error: str) -> "CheckOutcome":
        return cls(evaluated=False, error=error)

    @classmethod
    def hit(
        cls,
        categories: Optional[List[str]] = None,
        spans: Optional[List[Span]] = None,
        score: Optional[float] = None,
        detail: str = "",
        at_most: Optional[Action] = None,
    ) -> "CheckOutcome":
        return cls(
            triggered=True,
            categories=categories or [],
            spans=spans or [],
            score=score,
            detail=detail,
            at_most=at_most,
        )


@dataclass
class ControlVerdict:
    """One control's outcome, carrying the action it was configured with."""

    check: str
    stage: Stage
    action: Action
    outcome: CheckOutcome
    #: The item an item-level verdict is about (``chunk:<source>:<doc_id>:<key>``,
    #: ``chunk:<source>:<key>`` for a chunk with no document id, ``attachment:<id>``);
    #: ``None`` for a whole-text verdict.
    item_ref: Optional[str] = None

    @property
    def blocking(self) -> bool:
        return self.outcome.triggered and self.action is Action.BLOCK

    def as_log(self) -> Dict[str, Any]:
        return {
            "check": self.check,
            "stage": self.stage.value,
            "action": self.action.value,
            "triggered": self.outcome.triggered,
            "evaluated": self.outcome.evaluated,
            "categories": self.outcome.categories,
            "score": self.outcome.score,
            "detail": self.outcome.detail,
            "error": self.outcome.error,
            "match_count": len(self.outcome.spans),
            "item_ref": self.item_ref,
        }


@dataclass
class StageDecision:
    """The engine's aggregate answer for one stage."""

    stage: Stage
    text: str
    blocked: bool = False
    redacted: bool = False
    block_message: Optional[str] = None
    verdicts: List[ControlVerdict] = field(default_factory=list)
    # The text as it was scanned, before any redaction. Span offsets belong to
    # this string; once ``text`` has been masked they no longer index it, so
    # anything resolving a span back to its matched value must read this.
    original_text: Optional[str] = None

    @property
    def scanned_text(self) -> str:
        """The string span offsets are valid against."""
        return self.original_text if self.original_text is not None else self.text

    @property
    def triggered(self) -> List[ControlVerdict]:
        return [v for v in self.verdicts if v.outcome.triggered]

    @property
    def unevaluated(self) -> List[ControlVerdict]:
        return [v for v in self.verdicts if not v.outcome.evaluated]

    @property
    def clean(self) -> bool:
        return not self.blocked and not self.redacted and not self.triggered

    def categories(self) -> List[str]:
        seen: List[str] = []
        for verdict in self.triggered:
            for category in verdict.outcome.categories:
                if category not in seen:
                    seen.append(category)
        return seen

    def as_log(self) -> Dict[str, Any]:
        return {
            "stage": self.stage.value,
            "blocked": self.blocked,
            "redacted": self.redacted,
            "categories": self.categories(),
            "verdicts": [v.as_log() for v in self.verdicts if v.outcome.triggered or not v.outcome.evaluated],
        }


TOOL_RESULT_BLOCKED_NOTE = (
    "[Tool result withheld by a content policy. Tell the user the "
    "result could not be used; do not speculate about its contents.]"
)


def resolve_tool_result(result: Any, decision: Optional[StageDecision]) -> Any:
    """Reduce a tool-result verdict to the text the caller may use.

    Shared by the executor path and the client-resume path so a result that
    was blocked server-side and one blocked on resume read identically.
    """
    if decision is None:
        return result
    if decision.blocked:
        return TOOL_RESULT_BLOCKED_NOTE
    return decision.text if decision.redacted else result


def merge_spans(text: str, spans: List[Span]) -> List[Span]:
    """``spans`` clamped to ``text`` and unioned where they overlap, in order.

    Overlapping spans are unioned, not deduplicated: two checks that both match
    the same region must not leave the un-overlapped remainder in the clear.
    Dropping the later span used to mean a 4-char ``BIN`` hit beat a 16-char
    ``CREDIT_CARD`` hit at the same offset and twelve digits survived.

    Args:
        text: The text the spans index.
        spans: The matched regions.

    Returns:
        The regions to mask, each keeping the first span's label and replacement.
    """
    clamped: List[Span] = []
    for span in spans:
        start = max(0, span.start)
        end = min(len(text), span.end)
        if start >= end:
            continue
        clamped.append(
            span if (start, end) == (span.start, span.end)
            else Span(start, end, span.label, span.replacement)
        )
    merged: List[Span] = []
    for span in sorted(clamped, key=lambda s: (s.start, -s.end)):
        if merged and span.start < merged[-1].end:
            previous = merged[-1]
            if span.end > previous.end:
                merged[-1] = Span(
                    previous.start, span.end, previous.label, previous.replacement
                )
            continue
        merged.append(span)
    return merged


def apply_spans(text: str, spans: List[Span]) -> str:
    """Replace ``spans`` in ``text``, right-to-left so offsets stay valid (``merge_spans`` unions overlaps)."""
    if not spans:
        return text
    out = text
    for span in reversed(merge_spans(text, spans)):
        out = out[: span.start] + span.masked_with() + out[span.end :]
    return out


def splice_redactions(decision: StageDecision, swaps: List[Tuple[int, int, str]]) -> str:
    """``decision``'s text with each swapped region of the text it scanned written anew, every mask kept.

    For a text part of which was rendered again after the scan (the retrieved
    documents' labels, once masked on the documents): each swap replaces its
    region of ``decision.scanned_text`` and the rest reads as the redaction
    left it, so a match that ran across the regions (a private key split over
    two documents) stays masked whole. A mask inside a swap is put into the
    swap's text by value, as the new text renders mostly the same values;
    longer values go first, so one that holds another is masked whole. A mask
    reaching out of a swap wins over it: the region they cover together
    becomes that mask, so nothing it covered is written back.

    Args:
        decision: A verdict on the scanned text; not blocked.
        swaps: ``(start, end, text)`` regions of the scanned text, in order and not overlapping.

    Returns:
        The text to use.
    """
    if not swaps:
        return decision.text
    scanned = decision.scanned_text
    masks: List[Span] = []
    if decision.redacted:
        masks = merge_spans(scanned, [
            span
            for verdict in decision.verdicts
            if verdict.action is Action.REDACT and verdict.outcome.evaluated and verdict.outcome.triggered
            for span in verdict.outcome.spans
        ])
    regions = sorted(
        [(span.start, span.end, span) for span in masks] + [(start, end, text) for start, end, text in swaps],
        key=lambda region: (region[0], -region[1]),
    )
    groups: List[List[Tuple[int, int, Any]]] = []
    for region in regions:
        if groups and region[0] < max(end for _start, end, _part in groups[-1]):
            groups[-1].append(region)
        else:
            groups.append([region])
    out, cursor = [], 0
    for group in groups:
        start, end = group[0][0], max(region[1] for region in group)
        swapped = [region for region in group if isinstance(region[2], str)]
        spans = [part for _start, _end, part in group if isinstance(part, Span)]
        if len(swapped) == 1 and swapped[0][:2] == (start, end):
            replacement = swapped[0][2]
            for span in sorted(spans, key=lambda s: s.end - s.start, reverse=True):
                replacement = replacement.replace(scanned[span.start:span.end], span.masked_with())
        else:
            # Only masks, or a mask reaching out of a swap (and so always one here).
            replacement = spans[0].masked_with()
        out.append(scanned[cursor:start])
        out.append(replacement)
        cursor = end
    out.append(scanned[cursor:])
    return "".join(out)

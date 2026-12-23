"""Type definitions for compression module."""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

# Earlier versions appended a summary row to the conversation after each
# mid-turn compression. None are written now, but stored ones remain: history
# replay, the chat view, shared links and search leave them out. Rows from
# after the marker existed carry ``metadata[COMPRESSION_SUMMARY_MARKER]``.
COMPRESSION_SUMMARY_PROMPT = "[Context Compression Summary]"
COMPRESSION_SUMMARY_MARKER = "compression_summary"

# ``history_snapshot`` of a summary, or a turn, that holds no share link's
# snapshot. Not None, which says that nothing is known about it.
NO_SNAPSHOT = "none"


def is_usable_compression_point(point: Any) -> bool:
    """True when a saved compression point can stand in for the history it
    covers: a non-blank summary and, when recorded, a positive token count.

    Earlier versions persisted points with an empty summary (a 494k-token
    conversation was "compressed" to 0 tokens in production); reusing such a
    point would drop the history it covers and replace it with nothing.
    """
    if not isinstance(point, dict):
        return False
    summary = point.get("compressed_summary")
    if not isinstance(summary, str) or not summary.strip():
        return False
    count = point.get("compressed_token_count")
    if count is None:
        return True
    try:
        return int(count) > 0
    except (TypeError, ValueError):
        return False


def latest_usable_compression_point(points: Any) -> Optional[Dict[str, Any]]:
    """The most recent point that ``is_usable_compression_point``, or None."""
    for point in reversed(list(points or [])):
        if is_usable_compression_point(point):
            return point
    return None


def is_compression_summary_row(query: Any) -> bool:
    """True for a summary row stored by an earlier version.

    Rows written since the marker exists are recognised by it alone. Rows
    written before it are recognised by the label only when nothing marks them
    as a real turn (no tool calls, no per-turn metadata), so a user who types
    the label text as a question keeps that turn in their history.
    """
    if not isinstance(query, dict):
        return False
    metadata = query.get("metadata")
    if isinstance(metadata, dict) and metadata.get(COMPRESSION_SUMMARY_MARKER) is True:
        return True
    return (
        query.get("prompt") == COMPRESSION_SUMMARY_PROMPT
        and not query.get("tool_calls")
        and not metadata
    )


def _turn_failed(query: Any) -> bool:
    """Whether a stored turn failed: with no answer, or after some of its text."""
    if not isinstance(query, dict):
        return False
    # A turn that failed after some text is stored complete, with its error.
    return query.get("status") == "failed" or bool((query.get("metadata") or {}).get("error"))


def failed_turn_ids(conversation: Dict[str, Any]) -> List[str]:
    """Row ids of the turns that had failed when ``conversation`` was read, which ``without_failed_turns`` leaves out."""
    return [
        str(query["id"]) for query in conversation.get("queries") or [] if _turn_failed(query) and query.get("id")
    ]


def _left_out_failed_turns(point: Any, queries: List[Any]) -> bool:
    """Whether the turns a compression point left out are the ones that failed.

    A point reaches the turns up to its ``query_index`` and, made during a
    turn, up to that turn, whose tool work it holds. Its ``excluded_failed``
    lists the turns its read saw as failed and left out. Any other turn it
    reaches may be in it: a page that lost its stream asks again while the
    first turn still runs, so a turn can fail after the read, however the two
    are dated. A point without the list left none out. A turn it left out can
    also be answered after all, and would then be missing from the history.

    Args:
        point: A saved compression point.
        queries: The conversation's turns, in order.

    Returns:
        True when the point can stand in for the turns it reaches.
    """
    if not isinstance(point, dict):
        return True
    excluded = {str(turn) for turn in point.get("excluded_failed") or []}
    made_in = str(point.get("turn_message_id") or "")
    reach = max((i for i in (point.get("query_index"), point.get("turn_index")) if isinstance(i, int)), default=-1)
    for index, query in enumerate(queries):
        turn_id = str(query.get("id") or "") if isinstance(query, dict) else ""
        if index > reach and not (made_in and turn_id == made_in):
            continue
        if _turn_failed(query) != (turn_id in excluded):
            return False
    return True


def _with_points(conversation: Dict[str, Any], kept: List[Any]) -> Dict[str, Any]:
    """The conversation with only the ``kept`` of its compression points; itself when that is all of them."""
    compression = conversation.get("compression_metadata") or {}
    if len(kept) == len(compression.get("compression_points") or []):
        return conversation
    latest = latest_usable_compression_point(kept) or {}
    return {
        **conversation,
        "compression_metadata": {
            **compression,
            "is_compressed": bool(kept),
            "compression_points": kept,
            "last_compression_at": latest.get("timestamp"),
        },
    }


def _lacks_a_turn(point: Any, queries: List[Any]) -> bool:
    """Whether a compression point left out one of the turns up to its ``query_index``.

    A turn left out after that index is still replayed word for word, so it
    is not missing.
    """
    if not isinstance(point, dict):
        return False
    excluded = {str(turn) for turn in point.get("excluded_failed") or []}
    covered = point.get("query_index")
    if not excluded or not isinstance(covered, int):
        return False
    return any(isinstance(query, dict) and str(query.get("id") or "") in excluded for query in queries[: covered + 1])


def without_response_id(turn: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of a history ``turn`` that a new turn cannot chain onto (``metadata.response_id`` removed).

    Args:
        turn: A history entry, as the caller sent it.

    Returns:
        The entry, its metadata copied without ``response_id``; the entry
        itself when it has no metadata.
    """
    metadata = turn.get("metadata") if isinstance(turn, dict) else None
    if not isinstance(metadata, dict) or "response_id" not in metadata:
        return turn
    return {**turn, "metadata": {k: v for k, v in metadata.items() if k != "response_id"}}


def without_unlike_chain(queries: List[Any], left_out: Iterable[str]) -> List[Any]:
    """The turns, with no ``response_id`` to chain onto when its transcript differs from the new turn's history.

    A new turn can go on from the transcript the provider stored behind the
    last replayed turn's answer, and then sends no history of its own. That
    transcript holds the turns before it except those its ``excluded_failed``
    metadata lists: the turns the history it was answered with left out.

    Args:
        queries: The conversation's turns, in order.
        left_out: Row ids of the turns the new turn's history leaves out.

    Returns:
        A copy when the chain has to go; ``queries`` itself otherwise.
    """
    left_out = set(left_out)
    last = next(
        (
            index
            for index in reversed(range(len(queries)))
            if isinstance(queries[index], dict)
            and not is_compression_summary_row(queries[index])
            and str(queries[index].get("id") or "") not in left_out
        ),
        None,
    )
    turn = queries[last] if last is not None else {}
    metadata = turn.get("metadata")
    if not isinstance(metadata, dict) or not metadata.get("response_id"):
        return queries
    earlier = {str(query["id"]) for query in queries[:last] if isinstance(query, dict) and query.get("id")}
    unsent = {str(turn_id) for turn_id in metadata.get("excluded_failed") or []}
    if earlier & unsent == earlier & left_out:
        return queries
    return [*queries[:last], without_response_id(turn), *queries[last + 1:]]


def history_start(
    link_id: Any, snapshot: List[Dict[str, Any]], dropped: int = 0, summarized: Optional[str] = None
) -> Optional[str]:
    """What a turn's history starts with instead of the conversation's own first turn, as a value to compare.

    Kept beside the turn's stored response (``history_start`` metadata), whose
    transcript starts the same way.

    Args:
        link_id: The share link the question came through, if any.
        snapshot: The turns of that link's snapshot the history opens with.
        dropped: How many of the conversation's own oldest turns were cut to fit.
        summarized: The :func:`snapshot_id` its summary holds, when no turn of that snapshot is replayed next to it.

    Returns:
        A fingerprint; None when the history is the conversation's own turns, from the first one.
    """
    summarized = None if snapshot or summarized == NO_SNAPSHOT else summarized
    if not snapshot and not dropped and not summarized:
        return None
    # The turns too: the owner can edit or retry a shared turn, and the link then shows other text.
    opening = [str(link_id).lower() if snapshot else None, snapshot, dropped, *([summarized] if summarized else [])]
    return hashlib.sha256(json.dumps(opening, sort_keys=True, default=str).encode()).hexdigest()


def snapshot_id(link_id: Any, snapshot: Optional[List[Dict[str, Any]]]) -> str:
    """The share link's snapshot a turn opens with, as the value its summaries record (``history_snapshot``).

    Of the whole snapshot, whatever part of it fits a turn: a summary made
    from the newest shared turns is as current as those turns are.

    Args:
        link_id: The share link the question came through, if any.
        snapshot: Every turn the link shows.

    Returns:
        A fingerprint of the link and its turns; ``NO_SNAPSHOT`` without any.
    """
    return history_start(link_id, snapshot or []) or NO_SNAPSHOT


def _saved_points(conversation: Dict[str, Any]) -> List[Any]:
    return (conversation.get("compression_metadata") or {}).get("compression_points") or []


def has_unrecorded_summary(conversation: Dict[str, Any]) -> bool:
    """Whether a saved compression point doesn't say which snapshot it holds: older ones don't."""
    return any(isinstance(point, dict) and not point.get("history_snapshot") for point in _saved_points(conversation))


def without_other_snapshots(conversation: Dict[str, Any], snapshot: str, *, unrecorded: bool) -> Dict[str, Any]:
    """The conversation without the compression points that hold another share link's snapshot, or an older one.

    A summary made while a visit's question is answered is made from the whole
    history, the snapshot in front included. The owner can change a shared
    turn since, and the visit can go on through another link or none. Such a
    summary would bring the old snapshot back, so an earlier point, or the
    turns themselves, stand in for it.

    Args:
        conversation: The conversation, with its ``compression_metadata``.
        snapshot: The :func:`snapshot_id` of the history that will use the points.
        unrecorded: Whether to keep points that don't say what they hold.

    Returns:
        A copy; ``conversation`` itself when there is nothing to leave out.
    """
    def _fits(point: Any) -> bool:
        held = point.get("history_snapshot") if isinstance(point, dict) else NO_SNAPSHOT
        return held in (NO_SNAPSHOT, snapshot) if held else unrecorded

    return _with_points(conversation, [point for point in _saved_points(conversation) if _fits(point)])


def without_unlike_start(history: List[Dict[str, Any]], start: Optional[str]) -> List[Dict[str, Any]]:
    """The history, with no ``response_id`` to chain onto when that response's transcript starts differently.

    A chained request sends only what follows the last answer, so whatever
    the history starts with has to be in the stored transcript already, and
    nothing else may be.

    Args:
        history: The new turn's history, oldest first, as it will be sent.
        start: Its :func:`history_start`.

    Returns:
        A copy when the chain has to go; ``history`` itself otherwise.
    """
    metadata = history[-1].get("metadata") if history else None
    if not isinstance(metadata, dict) or not metadata.get("response_id") or metadata.get("history_start") == start:
        return history
    return [*history[:-1], without_response_id(history[-1])]


def without_partial_summaries(conversation: Dict[str, Any]) -> Dict[str, Any]:
    """The conversation without the compression points that lack one of its turns.

    For a history that replays failed turns. A point made for one that leaves
    them out (``without_failed_turns``) stands in for turns it does not hold,
    which would then be missing from the history, so an earlier point, or the
    turns themselves, stand in for it. The same goes for a stored response the
    last turn could be chained onto (``without_unlike_chain``).

    Args:
        conversation: The conversation, with its ``queries``.

    Returns:
        A copy; ``conversation`` itself when there is nothing to leave out.
    """
    queries = conversation.get("queries") or []
    points = (conversation.get("compression_metadata") or {}).get("compression_points") or []
    conversation = _with_points(conversation, [point for point in points if not _lacks_a_turn(point, queries)])
    chained = without_unlike_chain(queries, ())
    return conversation if chained is queries else {**conversation, "queries": chained}


def without_failed_turns(conversation: Dict[str, Any]) -> Dict[str, Any]:
    """The conversation with its failed turns marked as rows no history replays or summarizes.

    For a chat whose client replaces a failed question on screen but adds the
    retry as a new turn. The rows keep their places, which compression points
    are indexed by; only this copy is marked, the way summary rows are. Saved
    compression points that may hold a failed turn, or that lack one answered
    since, are left out of it, so an earlier point, or the turns themselves,
    stand in for the history. A stored response made from other turns can't be
    chained onto either (``without_unlike_chain``).

    Args:
        conversation: The conversation, with its ``queries``.

    Returns:
        A copy; ``conversation`` itself when there is nothing to leave out.
    """
    queries = conversation.get("queries") or []
    points = (conversation.get("compression_metadata") or {}).get("compression_points") or []
    kept = [point for point in points if _left_out_failed_turns(point, queries)]
    replayed = queries
    if any(_turn_failed(query) for query in queries):
        replayed = [
            {**query, "metadata": {**(query.get("metadata") or {}), COMPRESSION_SUMMARY_MARKER: True}}
            if _turn_failed(query)
            else query
            for query in queries
        ]
    replayed = without_unlike_chain(replayed, failed_turn_ids(conversation))
    if len(kept) == len(points) and replayed is queries:
        return conversation
    return {**_with_points(conversation, kept), "queries": replayed}


@dataclass
class CompressionMetadata:
    """Metadata about a compression operation."""

    timestamp: datetime
    query_index: int
    compressed_summary: str
    original_token_count: int
    compressed_token_count: int
    compression_ratio: float
    model_used: str
    compression_prompt_version: str
    # Mid-turn points: position and row id of the turn whose tool work the
    # summary holds. Its question and answer stay out of the point, so they
    # are replayed; the point is not stored once that row is gone.
    turn_index: Optional[int] = None
    turn_message_id: Optional[str] = None
    # Row ids of the failed turns left out of the history the summary was
    # made from; for a mid-turn point, of the history its turn began with.
    # Empty for a turn that replays failed turns.
    excluded_failed: Optional[List[str]] = None
    # The share link's snapshot in the summary (``snapshot_id``), or
    # ``NO_SNAPSHOT``. None when it can't be told.
    history_snapshot: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for DB storage."""
        data = {
            "timestamp": self.timestamp,
            "query_index": self.query_index,
            "compressed_summary": self.compressed_summary,
            "original_token_count": self.original_token_count,
            "compressed_token_count": self.compressed_token_count,
            "compression_ratio": self.compression_ratio,
            "model_used": self.model_used,
            "compression_prompt_version": self.compression_prompt_version,
        }
        if self.turn_index is not None:
            data["turn_index"] = self.turn_index
        if self.turn_message_id:
            data["turn_message_id"] = self.turn_message_id
        if self.excluded_failed:
            data["excluded_failed"] = list(self.excluded_failed)
        if self.history_snapshot:
            data["history_snapshot"] = self.history_snapshot
        return data


@dataclass
class CompressionResult:
    """Result of a compression operation."""

    success: bool
    compressed_summary: Optional[str] = None
    recent_queries: List[Dict[str, Any]] = field(default_factory=list)
    metadata: Optional[CompressionMetadata] = None
    error: Optional[str] = None
    compression_performed: bool = False
    # When the conversation was last compressed — the point this turn's
    # history reflects, whether it was made now or reused from the DB.
    last_compression_at: Optional[Any] = None
    # Row ids of the failed turns left out of the summary and the queries.
    excluded_failed: List[str] = field(default_factory=list)
    # The snapshot the summary holds, as on its point (``CompressionMetadata.history_snapshot``).
    history_snapshot: Optional[str] = None

    @classmethod
    def success_with_compression(
        cls,
        summary: str,
        queries: List[Dict],
        metadata: CompressionMetadata,
        last_compression_at: Optional[Any] = None,
    ) -> "CompressionResult":
        """Create a successful result with compression."""
        return cls(
            success=True,
            compressed_summary=summary,
            recent_queries=queries,
            metadata=metadata,
            compression_performed=True,
            last_compression_at=(
                last_compression_at
                if last_compression_at is not None
                else getattr(metadata, "timestamp", None)
            ),
        )

    @classmethod
    def success_from_existing(
        cls,
        summary: Optional[str],
        queries: List[Dict],
        last_compression_at: Optional[Any] = None,
    ) -> "CompressionResult":
        """A previously saved compression point applied to this turn.

        No LLM call was made; the summary and the queries after its point
        are what the turn replays instead of the raw history.
        """
        return cls(
            success=True,
            compressed_summary=summary,
            recent_queries=queries,
            compression_performed=False,
            last_compression_at=last_compression_at,
        )

    @classmethod
    def success_no_compression(cls, queries: List[Dict]) -> "CompressionResult":
        """Create a successful result without compression needed."""
        return cls(
            success=True,
            recent_queries=queries,
            compression_performed=False,
        )

    @classmethod
    def failure(cls, error: str) -> "CompressionResult":
        """Create a failure result."""
        return cls(success=False, error=error, compression_performed=False)

    def as_history(self) -> List[Dict[str, str]]:
        """
        Convert recent queries to history format.

        Returns:
            List of prompt/response dicts (with thought when present so
            DeepSeek-style providers can re-attach reasoning_content on
            replay).
        """
        out: List[Dict[str, str]] = []
        for q in self.recent_queries:
            if is_compression_summary_row(q):
                continue
            entry: Dict[str, str] = {
                "prompt": q["prompt"],
                "response": q["response"],
            }
            if q.get("thought"):
                entry["thought"] = q["thought"]
            if q.get("tool_calls"):
                entry["tool_calls"] = q["tool_calls"]
            out.append(entry)
        return out

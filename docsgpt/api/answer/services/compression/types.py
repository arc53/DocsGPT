"""Type definitions for compression module."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Union

# Earlier versions appended a summary row to the conversation after each
# mid-turn compression. None are written now, but stored ones remain: history
# replay, the chat view, shared links and search leave them out. Rows from
# after the marker existed carry ``metadata[COMPRESSION_SUMMARY_MARKER]``.
COMPRESSION_SUMMARY_PROMPT = "[Context Compression Summary]"
COMPRESSION_SUMMARY_MARKER = "compression_summary"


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


def _moment(value: Any) -> Optional[datetime]:
    """A stored timestamp (a datetime or its ISO text) as an aware datetime, or None."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _may_hold_failed_turn(point: Any, queries: List[Any]) -> bool:
    """Whether a compression point may hold a turn that failed.

    It holds the tool work of the turn it was made in. It also holds every
    turn it reaches that had not failed yet: a page that lost its stream asks
    again while the first turn still runs. A point whose history was read after
    the failure left the turn out. That read is the point's
    ``history_read_at``: its ``timestamp`` is only set once the summary is
    written, and the row of the turn it was made in once the history is ready;
    a turn can fail before either. A point that can't say when it read is
    taken to hold the turn.

    Args:
        point: A saved compression point.
        queries: The conversation's turns, in order.

    Returns:
        True unless the point surely left every failed turn out.
    """
    if not isinstance(point, dict):
        return False
    turn_id = str(point.get("turn_message_id") or "")
    made_in = next((q for q in queries if turn_id and isinstance(q, dict) and str(q.get("id")) == turn_id), None)
    read_at = _moment(point.get("history_read_at"))
    if turn_id:
        started_at = _moment(made_in.get("timestamp")) if made_in else None
        read_at = min(read_at, started_at) if read_at and started_at else None
    reach = max((i for i in (point.get("query_index"), point.get("turn_index")) if isinstance(i, int)), default=-1)
    for index, query in enumerate(queries):
        if not _turn_failed(query):
            continue
        if query is made_in:
            return True
        failed_at = _moment(query.get("updated_at"))
        if index <= reach and (read_at is None or failed_at is None or read_at <= failed_at):
            return True
    return False


def without_failed_turns(conversation: Dict[str, Any]) -> Dict[str, Any]:
    """The conversation with its failed turns marked as rows no history replays or summarizes.

    For a chat whose client replaces a failed question on screen but adds the
    retry as a new turn. The rows keep their places, which compression points
    are indexed by; only this copy is marked, the way summary rows are. Saved
    compression points that may hold a failed turn are left out of it, so an
    earlier point, or the turns themselves, stand in for the history.

    Args:
        conversation: The conversation, with its ``queries``.

    Returns:
        A copy; ``conversation`` itself when no turn failed.
    """
    queries = conversation.get("queries") or []
    if not any(_turn_failed(query) for query in queries):
        return conversation
    compression = conversation.get("compression_metadata") or {}
    points = compression.get("compression_points") or []
    kept = [point for point in points if not _may_hold_failed_turn(point, queries)]
    if len(kept) < len(points):
        latest = latest_usable_compression_point(kept) or {}
        compression = {
            **compression,
            "is_compressed": bool(kept),
            "compression_points": kept,
            "last_compression_at": latest.get("timestamp"),
        }
    return {
        **conversation,
        "compression_metadata": compression,
        "queries": [
            {**query, "metadata": {**(query.get("metadata") or {}), COMPRESSION_SUMMARY_MARKER: True}}
            if _turn_failed(query)
            else query
            for query in queries
        ],
    }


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
    # When the history in the summary was read, with its failed turns left
    # out; for a mid-turn point, when its turn began. Not set for a turn that
    # replays failed turns. A resumed turn has it as ISO text.
    history_read_at: Optional[Union[datetime, str]] = None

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
        if self.history_read_at is not None:
            data["history_read_at"] = self.history_read_at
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

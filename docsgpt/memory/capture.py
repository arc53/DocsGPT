"""Keep the original text a memory update reads, before anything can lose it.

The text goes into ``memory_updates`` as entries (one per message and tool call) packed into parts of
:data:`PART_CHARS`. Messages are kept whole; a tool's arguments and result keep their start and end
(:data:`TOOL_TEXT_CHARS`), and credentials are masked. No function here raises, and none calls a model.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import Connection, text

from docsgpt.memory import events
from docsgpt.memory.redaction import KEY_CHARS, mask_fields, redact
from docsgpt.memory.settings import MemoryScope, writable_tool_ids
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.memory_updates import MemoryUpdatesRepository
from docsgpt.storage.db.session import db_session

logger = logging.getLogger(__name__)

#: Characters of text one model call reads at most.
PART_CHARS = 48_000
#: Characters kept of one tool call's arguments, and of its result.
TOOL_TEXT_CHARS = 20_000

Entry = Dict[str, str]


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)


def _masked_ends(value: str, limit: int) -> str:
    """``value`` with its credentials masked and within ``limit`` characters: its start and its end.

    Masked before it is cut, with room for a key that crosses the cut: half a key looks like no key.
    """
    if len(value) <= limit:
        return redact(value)
    half = limit // 2
    start, end = redact(value[:half + KEY_CHARS])[:half], redact(value[-(half + KEY_CHARS):])[-half:]
    return f"{start}\n[… {len(value) - 2 * half} characters left out …]\n{end}"


def _is_event(query: Dict[str, Any], prompt: str) -> bool:
    """Whether a turn's prompt is what a background job or monitor reported, not something the user wrote."""
    # Lazy: docsgpt.background imports the answer services, which import this module.
    from docsgpt.background.wake import EVENT_HEADER

    metadata = query.get("metadata")
    return (isinstance(metadata, dict) and "wake" in metadata) or prompt.startswith(EVENT_HEADER)


def entries_of(queries: Iterable[Any]) -> List[Entry]:
    """The entries of a conversation's turns: what was asked, each tool call, and the answer.

    Args:
        queries: Turns with ``prompt``, ``response`` and ``tool_calls``.

    Returns:
        ``{role, text}`` entries (a tool's also has ``name`` and ``arguments``), empty text left out. The role is
        ``user``, ``assistant``, ``tool``, or ``event`` for what a background job or monitor reported.
    """
    entries: List[Entry] = []
    for query in queries:
        if not isinstance(query, dict):
            continue
        prompt = _as_text(query.get("prompt")).strip()
        if prompt:
            entries.append({"role": "event" if _is_event(query, prompt) else "user", "text": redact(prompt)})
        for call in query.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            result = call.get("result_full") if call.get("result_full") is not None else call.get("result")
            entries.append(
                {
                    "role": "tool",
                    "name": _as_text(call.get("action_name") or call.get("tool_name"))[:200],
                    "arguments": _masked_ends(_as_text(mask_fields(call.get("arguments"))), TOOL_TEXT_CHARS),
                    "text": _masked_ends(_as_text(mask_fields(result)), TOOL_TEXT_CHARS),
                }
            )
        response = _as_text(query.get("response")).strip()
        if response:
            entries.append({"role": "assistant", "text": redact(response)})
    return entries


def pack(entries: Iterable[Entry], max_chars: int) -> List[List[Entry]]:
    """Group entries, in order, into parts of at most ``max_chars``; a longer entry is cut into several."""
    parts: List[List[Entry]] = []
    room = 0
    for entry in entries:
        body = entry.get("text", "")
        fixed = {key: value for key, value in entry.items() if key != "text"}
        # The other fields count too, but leave at least half a part for the text.
        step = max(max_chars - sum(map(len, fixed.values())), max_chars // 2)
        for start in range(0, len(body), step) or [0]:
            piece = {**(fixed if start == 0 else {k: v for k, v in fixed.items() if k != "arguments"}),
                     "text": body[start:start + step]}
            size = sum(map(len, piece.values()))
            if not parts or size > room:
                parts.append([])
                room = max_chars
            parts[-1].append(piece)
            room -= size
    return parts


def _enqueue(
    conn: Connection, scope: MemoryScope, tool_id: str, trigger: str, dedupe_key: str, queries: List[dict], *,
    conversation_id: Optional[str], message_ids: Iterable[str],
) -> Optional[dict]:
    """Store turns as a queued update; None when they hold nothing a person or the assistant said, or are a repeat."""
    parts = pack(entries_of(queries), PART_CHARS)
    if not parts:
        return None
    return MemoryUpdatesRepository(conn).enqueue(
        user_id=scope.user_id,
        agent_id=scope.agent_id,
        tool_id=tool_id,
        trigger=trigger,
        dedupe_key=dedupe_key,
        source=parts,
        conversation_id=conversation_id,
        message_ids=message_ids,
        payer_id=scope.payer_id,
        run_kind=scope.run_kind,
        team_id=scope.team_id,
    )


def queue_turn(conn: Connection, scope: MemoryScope, message_id: str) -> Optional[dict]:
    """Queue the review of a finished turn, in the transaction that saves its answer.

    The answer and the review are committed together: neither can exist
    without the other. A savepoint keeps a failure here from undoing the answer.

    Args:
        conn: The answer's open transaction, its message already updated.
        scope: Whose memory it is.
        message_id: The answered message.

    Returns:
        The queued row (:func:`announce` it once committed), or None.
    """
    try:
        with conn.begin_nested():
            tool_ids = writable_tool_ids(conn, scope.agent_id, "turn")
            if not tool_ids:
                return None
            row = conn.execute(
                text(
                    "SELECT conversation_id::text AS conversation_id, prompt, response, tool_calls "
                    "FROM conversation_messages WHERE id = CAST(:id AS uuid) AND status = 'complete'"
                ),
                {"id": str(message_id)},
            ).mappings().fetchone()
            if row is None or not (row["prompt"] or "").strip():
                return None
            return _enqueue(
                conn, scope, tool_ids[0], "turn", f"turn:{message_id}", [dict(row)],
                conversation_id=row["conversation_id"], message_ids=[str(message_id)],
            )
    except Exception:
        logger.exception("queueing the memory review of message %s failed; the answer is saved", message_id)
        return None


def _content_hash(query: dict) -> str:
    calls = [
        [_as_text(c.get("call_id")), _as_text(c.get("action_name")), _as_text(c.get("arguments")),
         _as_text(c.get("result"))]
        for c in query.get("tool_calls") or [] if isinstance(c, dict)
    ]
    body = json.dumps([_as_text(query.get("prompt")), _as_text(query.get("response")), calls])
    return hashlib.sha256(body.encode("utf-8", "replace")).hexdigest()


def capture_messages(
    scope: Optional[MemoryScope], queries: Iterable[Any], *, conversation_id: Optional[str] = None
) -> Optional[dict]:
    """Commit the original turns a compression is about to summarize, and queue their review.

    Called right before the summary's model call, so the originals are kept
    whatever comes of it. Turns an update already holds are left out: a turn
    reviewed when it finished, or one an earlier compression covered, is not
    read twice.

    Args:
        scope: Whose memory it is; None captures nothing.
        queries: The turns in the summarized range, in order. Saved ones have
            an ``id``; the turn in progress has none and is told apart by its content.
        conversation_id: Their conversation, when it is saved.

    Returns:
        The queued row, or None when there was nothing new, the switch is off or it failed (logged).
    """
    if scope is None:
        return None
    try:
        turns = [q for q in queries if isinstance(q, dict)]
        with db_session() as conn:
            tool_ids = writable_tool_ids(conn, scope.agent_id, "compression")
            if not tool_ids:
                return None
            tool_id = tool_ids[0]
            ids = [str(q["id"]) for q in turns if looks_like_uuid(str(q.get("id") or ""))]
            covered = MemoryUpdatesRepository(conn).covered_messages(scope.user_id, tool_id, ids)
            turns = [q for q in turns if str(q.get("id") or "") not in covered]
            if not turns:
                return None
            held = [str(q["id"]) for q in turns if str(q.get("id") or "") in ids]
            loose = [_content_hash(q) for q in turns if str(q.get("id") or "") not in ids]
            key = json.dumps([scope.user_id, tool_id, str(conversation_id or ""), held, loose])
            row = _enqueue(
                conn, scope, tool_id, "compression", "compression:" + hashlib.sha256(key.encode()).hexdigest(), turns,
                conversation_id=conversation_id, message_ids=held,
            )
    except Exception:
        logger.exception(
            "keeping the messages of conversation %s for memory failed; the compression goes on", conversation_id
        )
        return None
    if row is not None:
        announce(row)
    return row


def announce(row: dict) -> None:
    """Start a committed update: tell the user's open tabs, and queue its task. Never raises or waits.

    Both go through Redis and try for a while when it is down, so they run in
    a thread, as an answer's title does. A task that can't be queued is not
    lost: the beat sweep picks the row up.
    """
    try:
        threading.Thread(target=_announce, args=(row,), name="docsgpt-memory-announce", daemon=True).start()
    except RuntimeError:
        logger.exception("could not start memory update %s; the sweep retries", row["id"])


def _announce(row: dict) -> None:
    events.publish_update(row)
    dispatch(str(row["id"]))


def dispatch(update_id: str, *, countdown: int = 0) -> None:
    """Queue the Celery task of an update; a failure is logged and left to the beat sweep."""
    try:
        from docsgpt.api.user.tasks import update_memory

        update_memory.apply_async(args=[update_id], countdown=countdown)
    except Exception:
        logger.exception("could not queue memory update %s; the sweep retries", update_id)

"""Steering instructions for a chat answer that is still running.

A user may send extra instructions while an answer streams ("Steer now").
They are stored here, under the answer's ``message_id``, because the stream
that must consume them may run in another process: the API holds the stream,
but a reconnect or a second tab must not lose or duplicate what was sent.

Each run owns one Redis key, a list whose first element is its lifecycle
marker (``open`` while the run accepts instructions) followed by the
instructions still waiting, oldest first. Because the marker and the queue
share one key, every step is a single atomic script:

* opening the queue for a reserved message id (at the run's start, and again
  when a paused turn resumes under the same id),
* accepting an instruction, which checks the marker and the free capacity and
  appends in one step, so an instruction is never acknowledged into a queue
  that is full or already closed,
* draining at a checkpoint, which hands each instruction to exactly one
  reader (``LPOP``-style) and keeps the queue open, and
* closing, which drains whatever is left and removes the key in the same
  step, so an enqueue either lands before the close (and is delivered by it)
  or finds the key gone and is rejected. No instruction can be accepted for a
  run that has already finished, and none accepted is lost.

A mid-turn read is best-effort: without Redis a steer request reports failure
(never a false acknowledgement) and the run simply sees no instructions. The
final close is not: it is a lifecycle boundary, so it reports whether it was
confirmed (:class:`SteeringClose`) and the run fails closed when it was not.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Iterable, List, Optional

import redis

from docsgpt.cache import get_redis_instance

logger = logging.getLogger(__name__)

#: How long a queue waits for its run to reach a checkpoint.
STEERING_TTL_SECONDS = 2 * 3600

#: Read timeout of the steering client: a slow Redis must not stall the stream.
STEERING_SOCKET_TIMEOUT_SECONDS = 2

#: Key prefix of a running answer's steering queue.
_STEERING_PREFIX = "activity:steering:"

#: Most instructions one run may have waiting.
MAX_PENDING_INSTRUCTIONS = 20

#: Longest instruction accepted from a client, in characters.
MAX_INSTRUCTION_LENGTH = 4000

#: How many times the final close is attempted before it reports itself unconfirmed.
_CLOSE_ATTEMPTS = 2

#: The instruction was stored for the running answer.
STEERING_QUEUED = "queued"
#: No run is accepting instructions under this id any more (finished, or never started here).
STEERING_CLOSED = "closed"
#: The run already waits on ``MAX_PENDING_INSTRUCTIONS``; nothing was stored.
STEERING_FULL = "full"
#: Redis is unreachable, so delivery cannot be guaranteed; nothing was stored.
STEERING_UNAVAILABLE = "unavailable"

# Opens a run's queue, keeping what a paused turn left in it. KEYS: the queue.
# ARGV: the TTL. Returns 1.
_OPEN_LUA = """
local marker = redis.call('LINDEX', KEYS[1], 0)
if not marker then
    redis.call('RPUSH', KEYS[1], 'open')
end
redis.call('EXPIRE', KEYS[1], ARGV[1])
return 1
"""

# Accepts one instruction iff the run is still accepting and has room. KEYS: the
# queue. ARGV: the instruction, the capacity, the TTL. Returns 1 when stored, 0
# when the queue is closed or absent, -1 when it is full.
_ACCEPT_LUA = """
if redis.call('LINDEX', KEYS[1], 0) ~= 'open' then
    return 0
end
if redis.call('LLEN', KEYS[1]) - 1 >= tonumber(ARGV[2]) then
    return -1
end
redis.call('RPUSH', KEYS[1], ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[3])
return 1
"""

# Drains a checkpoint's instructions, leaving the queue open. KEYS: the queue.
# ARGV: the TTL. Returns the instructions, oldest first.
_TAKE_LUA = """
if redis.call('LINDEX', KEYS[1], 0) ~= 'open' then
    return {}
end
local items = redis.call('LRANGE', KEYS[1], 1, -1)
if #items > 0 then
    redis.call('LTRIM', KEYS[1], 0, 0)
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return items
"""

# Stops accepting and returns what is left, in one step. KEYS: the queue.
_CLOSE_LUA = """
local items = redis.call('LRANGE', KEYS[1], 1, -1)
redis.call('DEL', KEYS[1])
return items
"""


@dataclass(frozen=True)
class SteeringEntry:
    """One instruction waiting in a run's steering queue.

    Attributes:
        instruction: The user's instruction text.
        steering_id: The client-generated id that correlates this entry with
            its submission and SSE acknowledgement, or None for entries stored
            before correlation existed.
    """

    instruction: str
    steering_id: Optional[str] = None


@dataclass(frozen=True)
class SteeringClose:
    """The outcome of a turn's final steering checkpoint.

    Attributes:
        confirmed: Whether the queue is known to be closed, so an instruction
            sent after this point is rejected instead of accepted for a run
            that will never read it.
        instructions: What was still waiting when the queue closed, oldest
            first. Empty when nothing waited, and also when the close could not
            be confirmed — an unread queue is not known to be empty.
    """

    confirmed: bool
    instructions: List[SteeringEntry] = field(default_factory=list)


class SteeringUnconfirmed(RuntimeError):
    """The final checkpoint could not confirm that the queue stopped accepting.

    Raised so the turn fails closed: a run must not report success while its
    steering queue may still take an instruction it will never read.
    """


_steering_redis_instance: Optional[redis.Redis] = None
_steering_redis_failed = False
_steering_redis_lock = Lock()


def _steering_redis() -> Optional[redis.Redis]:
    """The client for steering queues, with bounded reads.

    A client that cannot be built is remembered as such: steering is optional
    for a turn, so it must never break one (or the cleanup that closes it).

    Returns:
        The client, or None when the shared client is unavailable.
    """
    global _steering_redis_instance, _steering_redis_failed
    if _steering_redis_instance is None and not _steering_redis_failed:
        shared = get_redis_instance()
        if shared is None:
            return None
        with _steering_redis_lock:
            if _steering_redis_instance is None and not _steering_redis_failed:
                try:
                    pool = shared.connection_pool
                    _steering_redis_instance = redis.Redis(
                        connection_pool=redis.ConnectionPool(
                            connection_class=pool.connection_class,
                            **{**pool.connection_kwargs, "socket_timeout": STEERING_SOCKET_TIMEOUT_SECONDS},
                        )
                    )
                except Exception:
                    logger.exception("activity: building the steering client failed")
                    _steering_redis_failed = True
    return _steering_redis_instance


def _key(message_id: str) -> str:
    """The steering queue of one message.

    Args:
        message_id: The running answer's message id.

    Returns:
        The Redis key holding its lifecycle marker and instructions.
    """
    return f"{_STEERING_PREFIX}{message_id}"


def _entries(raw: Optional[List[Any]]) -> List[SteeringEntry]:
    """Decode a script's list reply into steering entries, dropping blanks.

    Entries may be stored either as a JSON object carrying the instruction and
    its client-generated id (current format) or as a bare instruction string
    (legacy format); both are accepted so an in-flight queue keeps working
    across a deploy.

    Args:
        raw: The bytes the script returned, or None.

    Returns:
        The steering entries, oldest first.
    """
    result: List[SteeringEntry] = []
    for item in raw or []:
        text = item.decode("utf-8", "replace") if isinstance(item, bytes) else str(item)
        text = text.strip()
        if not text:
            continue
        steering_id: Optional[str] = None
        instruction = text
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            raw_instruction = parsed.get("instruction")
            if isinstance(raw_instruction, str) and raw_instruction.strip():
                instruction = raw_instruction.strip()
            raw_id = parsed.get("steering_id")
            if isinstance(raw_id, str) and raw_id.strip():
                steering_id = raw_id.strip()
        if instruction.strip():
            result.append(SteeringEntry(instruction=instruction, steering_id=steering_id))
    return result


def open_steering(message_id: Optional[str]) -> bool:
    """Start accepting instructions for a turn that has reserved ``message_id``.

    Called at the run's start, before its first model request, and again when
    a paused turn resumes: instructions the previous stream accepted and did
    not read are kept, so a resume never drops one.

    Args:
        message_id: The reserved answer's message id.

    Returns:
        True when the queue is open (or already was), False without Redis.
    """
    if not message_id:
        return False
    client = _steering_redis()
    if client is None:
        return False
    try:
        client.eval(_OPEN_LUA, 1, _key(message_id), STEERING_TTL_SECONDS)
        return True
    except Exception:
        # Debug only, like the other per-round Redis reads: a deployment
        # without Redis must not log on every turn (the steer request itself
        # reports the failure).
        logger.debug("activity: opening the steering queue failed for %s", message_id, exc_info=True)
        return False


def request_steering(
    message_id: str, instruction: str, steering_id: Optional[str] = None
) -> str:
    """Queue one instruction for the run writing ``message_id``.

    The accepting check, the capacity check and the append are one atomic
    step, so an instruction is never acknowledged for a run that has stopped
    accepting, nor silently dropped by a full queue.

    Args:
        message_id: The running answer's message id.
        instruction: The user's instruction, already validated and trimmed.

    Returns:
        One of :data:`STEERING_QUEUED`, :data:`STEERING_CLOSED`,
        :data:`STEERING_FULL` or :data:`STEERING_UNAVAILABLE`.
    """
    client = _steering_redis()
    if client is None:
        return STEERING_UNAVAILABLE
    payload = json.dumps(
        {"instruction": instruction, "steering_id": steering_id},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    try:
        stored = client.eval(
            _ACCEPT_LUA,
            1,
            _key(message_id),
            payload,
            MAX_PENDING_INSTRUCTIONS,
            STEERING_TTL_SECONDS,
        )
    except Exception:
        logger.exception("activity: storing a steering instruction failed for %s", message_id)
        return STEERING_UNAVAILABLE
    if stored == 1:
        return STEERING_QUEUED
    if stored == 0:
        return STEERING_CLOSED
    return STEERING_FULL


def take_steering_instructions(message_id: Optional[str]) -> List[SteeringEntry]:
    """Pop every instruction waiting for ``message_id``, oldest first.

    Called by the run at a mid-turn checkpoint. The drain is atomic, so an
    instruction is handed to exactly one reader, once, and the queue stays
    open for later rounds.

    Args:
        message_id: The running answer's message id, if it has one.

    Returns:
        The instructions in the order the user sent them; empty when none
        wait or Redis is unreachable.
    """
    if not message_id:
        return []
    client = _steering_redis()
    if client is None:
        return []
    try:
        raw = client.eval(_TAKE_LUA, 1, _key(message_id), STEERING_TTL_SECONDS)
    except Exception:
        logger.debug("activity: reading steering instructions failed for %s", message_id, exc_info=True)
        return []
    return _entries(raw)


def close_steering(message_id: Optional[str]) -> SteeringClose:
    """Stop accepting instructions for ``message_id`` and return what is left.

    The transition out of the accepting state and the final drain are one
    atomic step: a concurrent enqueue either lands first (and is returned
    here, for the turn to deliver) or finds the queue gone (and is rejected by
    :func:`request_steering`). Called at the turn's last checkpoint, before it
    can complete.

    Unlike the mid-turn drain, this does not guess: a close that Redis did not
    answer is reported unconfirmed, never as a closed empty queue, so the turn
    can fail closed instead of finishing while its queue still accepts. The
    key is left in place for that cleanup (and its TTL), so instructions
    accepted just before the failure are not thrown away here.

    Args:
        message_id: The running answer's message id, if it has one.

    Returns:
        The close result: whether closure was confirmed, and the instructions
        that were still waiting, oldest first.
    """
    if not message_id:
        # No reserved row, so no queue was ever opened under it.
        return SteeringClose(confirmed=True, instructions=[])
    client = _steering_redis()
    if client is None:
        if not _steering_redis_failed:
            # No shared Redis at all, so no steer request could ever have been
            # accepted here (they report unavailable): nothing to close.
            return SteeringClose(confirmed=True, instructions=[])
        # A shared Redis exists but this process could not reach it: an
        # instruction another worker accepted for this run may be waiting, so
        # closure is not something to guess at.
        logger.warning("activity: no steering client to close the queue of %s", message_id)
        return SteeringClose(confirmed=False, instructions=[])
    for attempt in range(_CLOSE_ATTEMPTS):
        try:
            raw = client.eval(_CLOSE_LUA, 1, _key(message_id))
        except Exception:
            logger.warning(
                "activity: closing the steering queue failed for %s (attempt %d/%d)",
                message_id,
                attempt + 1,
                _CLOSE_ATTEMPTS,
                exc_info=True,
            )
            continue
        return SteeringClose(confirmed=True, instructions=_entries(raw))
    return SteeringClose(confirmed=False, instructions=[])


def discard_steering(message_id: Optional[str]) -> None:
    """Drop a message's steering queue without delivering it.

    The cleanup of a turn that ended some other way than through
    :func:`close_steering` (failure, user Stop, supersession), so its key
    cannot outlive the run.

    Args:
        message_id: The answer's message id, if it has one.
    """
    if not message_id:
        return
    client = _steering_redis()
    if client is None:
        return
    try:
        client.delete(_key(message_id))
    except Exception:
        logger.debug("activity: discarding the steering queue failed for %s", message_id, exc_info=True)


def discard_steering_queues(message_ids: Iterable[str]) -> None:
    """Drop the queues of runs that were retired or superseded.

    Those streams will not reach another checkpoint to read an instruction,
    so their queues must not outlive them: a retry, an edited question or a
    truncated conversation replaces the turn.

    Args:
        message_ids: The retired message ids.
    """
    for message_id in message_ids:
        discard_steering(message_id)

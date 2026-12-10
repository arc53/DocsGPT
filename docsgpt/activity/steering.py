"""Steering instructions for a chat answer that is still running.

A user may send extra instructions while an answer streams ("Steer now").
They are stored here, under the answer's ``message_id``, because the stream
that must consume them may run in another process: the API holds the stream,
but a reconnect or a second tab must not lose or duplicate what was sent.

A queue starts with an acceptance marker followed by instructions in FIFO
order. Checkpoints acknowledge entries only after receiving the Redis reply.
The final read atomically stops acceptance. Redis failures leave the answer
independent of steering and leave unread instructions available for retry.
"""

from __future__ import annotations

import json
import logging
from contextlib import nullcontext
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Iterable, List, Optional
from uuid import uuid4

import redis

from docsgpt.activity.flags import _stop_redis

logger = logging.getLogger(__name__)

#: How long a queue waits for its run to reach a checkpoint.
STEERING_TTL_SECONDS = 2 * 3600

#: Key prefix of a running answer's steering queue.
_STEERING_PREFIX = "activity:steering:"

#: Most instructions one run may have waiting.
MAX_PENDING_INSTRUCTIONS = 20

#: Longest instruction accepted from a client, in characters.
MAX_INSTRUCTION_LENGTH = 4000

#: Attempts before a checkpoint reports that Redis did not confirm its read.
_CHECKPOINT_ATTEMPTS = 2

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
elseif marker ~= 'open' then
    return 0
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

# A close flips the marker before reading. Neither read removes any work.
_READ_LUA = """
local marker = redis.call('LINDEX', KEYS[1], 0)
if not marker then
    return {}
end
if ARGV[1] == 'close' then
    redis.call('LSET', KEYS[1], 0, 'closed')
elseif marker ~= 'open' then
    return {}
end
return redis.call('LRANGE', KEYS[1], 1, -1)
"""

# Only acknowledge entries whose read reply arrived. The stored payload has
# a unique receipt so retrying this operation cannot remove a later enqueue.
_ACK_LUA = """
for i = 1, #ARGV do
    redis.call('LREM', KEYS[1], 1, ARGV[i])
end
if redis.call('LLEN', KEYS[1]) == 1 and redis.call('LINDEX', KEYS[1], 0) == 'closed' then
    redis.call('DEL', KEYS[1])
end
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


@dataclass
class SteeringReader:
    """Serialize checkpoints and deduplicate retries within one execution."""

    lock: Any = field(default_factory=Lock)
    seen: set[bytes] = field(default_factory=set)


def _steering_redis() -> Optional[redis.Redis]:
    """Reuse the stop flag client and its bounded socket timeout."""
    try:
        return _stop_redis()
    except (redis.RedisError, OSError):
        logger.debug("activity: steering client unavailable", exc_info=True)
        return None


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
        return client.eval(_OPEN_LUA, 1, _key(message_id), STEERING_TTL_SECONDS) == 1
    except Exception:
        # Debug only, like the other per-round Redis reads: a deployment
        # without Redis must not log on every turn (the steer request itself
        # reports the failure).
        logger.debug("activity: opening the steering queue failed for %s", message_id, exc_info=True)
        return False


def resume_steering(previous_message_id: str, message_id: str) -> bool:
    """Move a waiting workflow queue to its newly reserved continuation row."""
    client = _steering_redis()
    if client is None:
        return False
    try:
        client.eval(
            """
            if redis.call('EXISTS', KEYS[2]) == 0 then
                if redis.call('EXISTS', KEYS[1]) == 1 then
                    redis.call('RENAME', KEYS[1], KEYS[2])
                else
                    redis.call('RPUSH', KEYS[2], 'open')
                end
            end
            redis.call('EXPIRE', KEYS[2], ARGV[1])
            """,
            2, _key(previous_message_id), _key(message_id), STEERING_TTL_SECONDS,
        )
    except (redis.RedisError, OSError):
        logger.debug("activity: could not move workflow steering queue", exc_info=True)
        return False
    return True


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
        {"instruction": instruction, "steering_id": steering_id, "receipt": uuid4().hex},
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


def _read_checkpoint(
    message_id: Optional[str], *, closing: bool, seen: Optional[set[bytes]] = None
) -> SteeringClose:
    """Read an atomic snapshot and acknowledge it only after receipt.

    The execution owns the reader. It remembers entries whose acknowledgement
    may have failed so a later checkpoint can retry it without reapplying them.
    """
    if not message_id:
        return SteeringClose(confirmed=True)
    client = _steering_redis()
    if client is None:
        return SteeringClose(confirmed=False)
    key = _key(message_id)
    for _ in range(_CHECKPOINT_ATTEMPTS):
        try:
            raw = client.eval(_READ_LUA, 1, key, "close" if closing else "read")
            break
        except (redis.RedisError, OSError):
            logger.debug("activity: steering checkpoint failed for %s", message_id, exc_info=True)
    else:
        return SteeringClose(confirmed=False)

    fresh = raw if seen is None else [item for item in raw if item not in seen]
    try:
        client.eval(_ACK_LUA, 1, key, *raw)
    except (redis.RedisError, OSError):
        logger.debug("activity: steering acknowledgement failed for %s", message_id, exc_info=True)
        if seen is not None:
            seen.update(raw)
    else:
        if seen is not None:
            seen.clear()
    return SteeringClose(confirmed=True, instructions=_entries(fresh))


def take_steering_instructions(
    message_id: Optional[str], *, reader: Optional[SteeringReader] = None
) -> List[SteeringEntry]:
    """Read pending instructions in FIFO order and leave acceptance open."""
    with reader.lock if reader is not None else nullcontext():
        return _read_checkpoint(message_id, closing=False, seen=reader.seen if reader else None).instructions


def close_steering(
    message_id: Optional[str], *, reader: Optional[SteeringReader] = None
) -> SteeringClose:
    """Stop accepting instructions atomically with reading the last batch."""
    with reader.lock if reader is not None else nullcontext():
        return _read_checkpoint(message_id, closing=True, seen=reader.seen if reader else None)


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

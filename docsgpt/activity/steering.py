"""Steering instructions for a chat answer that is still running.

A native answer owns a PostgreSQL queue under its reserved message ID.
Its checkpoints claim entries without removing them before journal commit.
The Redis helpers retain their read/ack semantics for legacy callers.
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
#: Redis did not confirm acceptance; retry with the same steering ID.
STEERING_UNAVAILABLE = "unavailable"

# Opens a run's queue. KEYS: the queue.
# ARGV: the TTL. Returns 1.
_OPEN_LUA = """
local marker = redis.call('LINDEX', KEYS[1], 0)
if not marker then
    redis.call('RPUSH', KEYS[1], 'open')
    redis.call('EXPIRE', KEYS[1], ARGV[1])
elseif marker ~= 'open' then
    return 0
end
return 1
"""

# Accepts one instruction iff the run is still accepting and has room. KEYS: the
# queue, accepted-ID hash and acknowledged-ID set. ARGV: payload, capacity,
# TTL, steering ID. Returns 1 when stored, 0
# when the queue is closed or absent, -1 when it is full.
_ACCEPT_LUA = """
if redis.call('LINDEX', KEYS[1], 0) ~= 'open' then
    return 0
end
if ARGV[4] ~= '' then
    if redis.call('HEXISTS', KEYS[2], ARGV[4]) == 1 or redis.call('SISMEMBER', KEYS[3], ARGV[4]) == 1 then
        return 1
    end
end
if redis.call('LLEN', KEYS[1]) - 1 >= tonumber(ARGV[2]) then
    return -1
end
redis.call('RPUSH', KEYS[1], ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[3])
redis.call('EXPIRE', KEYS[3], ARGV[3])
if ARGV[4] ~= '' then
    redis.call('HSET', KEYS[2], ARGV[4], '1')
    redis.call('EXPIRE', KEYS[2], ARGV[3])
end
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
# Move its ID out of the accepted hash but remember it while the queue is open.
_ACK_LUA = """
for i = 2, #ARGV do
    if redis.call('LREM', KEYS[1], 1, ARGV[i]) == 1 then
        local ok, entry = pcall(cjson.decode, ARGV[i])
        if ok and type(entry) == 'table' and type(entry.steering_id) == 'string' then
            redis.call('HDEL', KEYS[2], entry.steering_id)
            redis.call('SADD', KEYS[3], entry.steering_id)
        end
    end
end
if redis.call('LLEN', KEYS[1]) == 1 and redis.call('LINDEX', KEYS[1], 0) == 'closed' then
    redis.call('DEL', KEYS[1], KEYS[2], KEYS[3])
else
    redis.call('EXPIRE', KEYS[3], ARGV[1])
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

    def not_applied_event(self) -> dict[str, Any]:
        """Report an instruction that could not reach a model checkpoint."""
        return {
            "type": "steering",
            "instruction": self.instruction,
            "steering_id": self.steering_id,
            "status": "not_applied",
        }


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
    # A checkpoint may acknowledge Redis before its outcome reaches the API.
    unreported: list[dict[str, Any]] = field(default_factory=list)
    durable: bool = False
    claimed_ids: set[str] = field(default_factory=set)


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


def open_steering(message_id: Optional[str]) -> Optional[bool]:
    """Start accepting instructions for a turn that has reserved ``message_id``.

    Called before the run's first model request.

    Args:
        message_id: The reserved answer's message id.

    Returns:
        True when open, False when definitely rejected, None when unconfirmed.
    """
    if not message_id:
        return False
    client = _steering_redis()
    if client is None:
        return None
    try:
        return client.eval(_OPEN_LUA, 1, _key(message_id), STEERING_TTL_SECONDS) == 1
    except Exception:
        # Debug only, like the other per-round Redis reads: a deployment
        # without Redis must not log on every turn (the steer request itself
        # reports the failure).
        logger.debug("activity: opening the steering queue failed for %s", message_id, exc_info=True)
        return None


def ensure_steering_open(executor: Any) -> bool:
    """Whether this execution should deliver steering now, retrying an unconfirmed open.

    A run opens its queue before its first model request. When Redis does not
    confirm that open, the queue may or may not exist: treating it as
    unavailable would silently drop every instruction sent to this turn, so
    acceptance stays *pending* and each model checkpoint retries the open. A
    confirmed close is never reopened, and a definite rejection ends pending.

    Args:
        executor: The run's tool executor (``steering_enabled``,
            ``steering_pending``, ``steering_close_confirmed``, ``message_id``).

    Returns:
        True when the queue is open and its checkpoints should deliver.
    """
    if executor is None:
        return False
    if getattr(executor, "steering_enabled", False) is True:
        return True
    if not getattr(executor, "steering_pending", False):
        return False
    if getattr(executor, "steering_close_confirmed", None) is True:
        return False
    message_id = getattr(executor, "message_id", None)
    if not message_id:
        return False
    opened = open_steering(str(message_id))
    if opened is None:
        # Still unconfirmed: leave it pending and try again at the next checkpoint.
        return False
    executor.steering_pending = False
    executor.steering_enabled = opened
    return opened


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
            3,
            _key(message_id),
            _key(message_id) + ':accepted',
            _key(message_id) + ':acknowledged',
            payload,
            MAX_PENDING_INSTRUCTIONS,
            STEERING_TTL_SECONDS,
            steering_id or '',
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
    message_id: Optional[str],
    *,
    closing: bool,
    reader: Optional[SteeringReader] = None,
    acknowledge: bool = True,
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

    seen = reader.seen if reader is not None else None
    fresh = raw if seen is None else [item for item in raw if item not in seen]
    result = SteeringClose(confirmed=True, instructions=_entries(fresh))
    if reader is not None and acknowledge:
        reader.unreported.extend(entry.not_applied_event() for entry in result.instructions)
    if not acknowledge or (not raw and not closing):
        return result
    try:
        client.eval(_ACK_LUA, 3, key, key + ":accepted", key + ":acknowledged", STEERING_TTL_SECONDS, *raw)
    except (redis.RedisError, OSError):
        logger.debug("activity: steering acknowledgement failed for %s", message_id, exc_info=True)
        if seen is not None:
            seen.update(raw)
    else:
        if seen is not None:
            seen.clear()
    return result


def take_steering_instructions(
    message_id: Optional[str], *, reader: Optional[SteeringReader] = None
) -> List[SteeringEntry]:
    """Read pending instructions in FIFO order and leave acceptance open."""
    if reader is not None and reader.durable:
        return _durable_checkpoint(message_id, reader, closing=False).instructions
    with reader.lock if reader is not None else nullcontext():
        return _read_checkpoint(message_id, closing=False, reader=reader).instructions


def close_steering(
    message_id: Optional[str],
    *,
    reader: Optional[SteeringReader] = None,
    acknowledge: bool = True,
) -> SteeringClose:
    """Stop accepting instructions atomically with reading the last batch.

    A durable checkpoint always keeps the batch until its outcomes are journaled.
    """
    if reader is not None and reader.durable:
        return _durable_checkpoint(message_id, reader, closing=True, remember=acknowledge)
    with reader.lock if reader is not None else nullcontext():
        return _read_checkpoint(message_id, closing=True, reader=reader, acknowledge=acknowledge)


def _durable_checkpoint(
    message_id: Optional[str], reader: SteeringReader, *, closing: bool, remember: bool = True,
) -> SteeringClose:
    """Claim or close a native message's queue in its own transaction."""
    from sqlalchemy.exc import SQLAlchemyError

    from docsgpt.storage.db.repositories.steering import SteeringRepository
    from docsgpt.storage.db.session import db_session

    if not message_id:
        return SteeringClose(confirmed=True)
    with reader.lock:
        try:
            with db_session() as conn:
                repo = SteeringRepository(conn)
                entries = repo.close(message_id) if closing else repo.claim(message_id)
        except (SQLAlchemyError, OSError):
            logger.warning("Could not confirm steering checkpoint for %s", message_id, exc_info=True)
            return SteeringClose(confirmed=False)
        fresh = [entry for entry in entries if entry.steering_id not in reader.claimed_ids]
        reader.claimed_ids.update(entry.steering_id for entry in fresh if entry.steering_id)
        if remember:
            reader.unreported.extend(entry.not_applied_event() for entry in fresh)
        return SteeringClose(confirmed=True, instructions=fresh)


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
        key = _key(message_id)
        client.delete(key, key + ":accepted", key + ":acknowledged")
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

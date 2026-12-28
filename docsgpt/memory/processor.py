"""Run queued memory updates: the body of the ``update_memory`` task and of its beat sweep.

Each part of an update is one step: the model reads it with no transaction open, then its changes and the row's
progress are committed together, and only while the worker still holds the row. So a step that is tried again (a failed
call, a worker that died) never saves twice, and one that was saved is never read again.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import Connection

from docsgpt.memory import events, extraction
from docsgpt.memory.capture import dispatch
from docsgpt.memory.settings import writable_tool_ids
from docsgpt.quotas.payer import RUN_KINDS, billed_to
from docsgpt.quotas.run_limits import RunLimits
from docsgpt.quotas.service import NoPayerError, QuotaExceededError
from docsgpt.storage.db.repositories.memory_updates import MAX_ATTEMPTS, MemoryUpdatesRepository
from docsgpt.storage.db.session import db_readonly, db_session

logger = logging.getLogger(__name__)

TOKEN_USAGE_SOURCE = "memory"
#: Parts one task reads before it makes room for other work and queues the rest again.
PARTS_PER_TASK = 5
#: Seconds before a failed part is tried again, doubled each time.
RETRY_SECONDS = 60
#: Days a finished update stays listed in Activity (its longest look-back).
RETENTION_DAYS = 90

# Why an update failed, as Activity words it (``frontend`` keys ``activity.history.memory.errors.*``).
NO_MODEL = "no_model"
NO_PAYER = "no_payer"
LIMIT_REACHED = "limit_reached"
MODEL_FAILED = "model_failed"
INVALID_OUTPUT = "invalid_output"
INTERRUPTED = "interrupted"
#: These don't get better by trying again soon.
_FINAL = frozenset({NO_MODEL, NO_PAYER, LIMIT_REACHED})


class _LeaseLost(Exception):
    """Another worker took the update over, or its conversation was deleted."""


class _NotWanted(Exception):
    """The switch is off or the tool is gone by now."""


class _NoModel(Exception):
    """No model can run the user's background tasks."""


def _reason(exc: BaseException) -> str:
    """The error code of what stopped an update."""
    from docsgpt.llm.llm_creator import ModelNotAvailableError

    if isinstance(exc, (_NoModel, ModelNotAvailableError)):
        return NO_MODEL
    if isinstance(exc, NoPayerError):
        return NO_PAYER
    if isinstance(exc, QuotaExceededError):
        return LIMIT_REACHED
    if isinstance(exc, extraction.InvalidOutput):
        return INVALID_OUTPUT
    if isinstance(exc, SoftTimeLimitExceeded):
        return INTERRUPTED
    return MODEL_FAILED


def _build_llm(row: Dict[str, Any]) -> tuple[Any, str]:
    """The task model of the memory's owner, its calls recorded as the agent's memory work."""
    from docsgpt.core.model_utils import get_task_model_id
    from docsgpt.llm.llm_creator import create_stateless_llm

    user_id = row["user_id"]
    model_id = get_task_model_id(user_id)
    if not model_id:
        raise _NoModel()
    llm, _provider = create_stateless_llm(
        model_id, user_id, source=TOKEN_USAGE_SOURCE, request_id=f"memory:{row['id']}"
    )
    llm.agent_id = str(row["agent_id"])
    return llm, model_id


def _check_wanted(conn: Connection, row: Dict[str, Any]) -> None:
    """Raise :class:`_NotWanted` unless an update's switch is still on and its tool attached."""
    if str(row["tool_id"]) not in writable_tool_ids(conn, str(row["agent_id"]), row["trigger"]):
        raise _NotWanted()


def _drop(row: Dict[str, Any]) -> None:
    """End a claimed update nobody wants any more: it is deleted, or kept as the record of what it already saved."""
    update_id, token = str(row["id"]), str(row["lease_token"])
    with db_session() as conn:
        repo = MemoryUpdatesRepository(conn)
        current = repo.hold(update_id, token)
        if current is None:
            return
        if current.get("changes"):
            current = repo.finish(update_id, token)
        else:
            repo.discard(update_id, token)
    events.publish_update({**current, "status": "completed"})


def _run_part(row: Dict[str, Any], llm: Any, model_id: str, index: int, changes: List[dict]) -> List[dict]:
    """Read one part and save what it holds; returns the update's changes so far."""
    update_id, token = str(row["id"]), str(row["lease_token"])
    user_id, tool_id = row["user_id"], str(row["tool_id"])
    text_chars, memory_chars = extraction.text_budgets(model_id, user_id)
    proposed: List[extraction.MemoryChange] = []
    for entries in extraction.slices(row["source"][index], text_chars):
        with db_session() as conn:
            if MemoryUpdatesRepository(conn).hold(update_id, token) is None:
                raise _LeaseLost()
            memories = extraction.current_memories(conn, user_id, tool_id, entries, memory_chars)
        proposed.extend(
            extraction.propose(
                llm, entries, memories, said_at=str(row["created_at"]), unfinished=row["trigger"] == "compression"
            )
        )
    with db_session() as conn:
        repo = MemoryUpdatesRepository(conn)
        if repo.hold(update_id, token) is None:
            raise _LeaseLost()
        # The model took a while: the user may have turned this off since.
        _check_wanted(conn, row)
        changes = extraction.merge_changes(
            changes, extraction.apply_changes(conn, user_id, tool_id, proposed)
        )
        repo.advance(update_id, next_part=index + 1, changes=changes)
    return changes


def _run(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Read a claimed update's remaining parts, then finish it or hand it back; returns the row after."""
    update_id, token = str(row["id"]), str(row["lease_token"])
    payer, kind = row.get("payer_id"), row.get("run_kind")
    if not payer:
        raise NoPayerError(row["user_id"])
    limits = RunLimits.start(payer, bucket="agent", agent_id=str(row["agent_id"]))
    team_id = str(row["team_id"]) if row.get("team_id") else None
    with billed_to(payer, kind=kind if kind in RUN_KINDS else "chat", team_id=team_id, limits=limits):
        llm, model_id = _build_llm(row)
        first, total = int(row["next_part"]), len(row["source"])
        changes = list(row.get("changes") or [])
        for index in range(first, min(total, first + PARTS_PER_TASK)):
            changes = _run_part(row, llm, model_id, index, changes)
    with db_session() as conn:
        repo = MemoryUpdatesRepository(conn)
        if first + PARTS_PER_TASK < total:
            return repo.release(update_id, token)
        return repo.finish(update_id, token)


def _failed(row: Dict[str, Any], exc: BaseException) -> Optional[Dict[str, Any]]:
    """Put a stopped update back for another try, or end it as failed; returns the row after."""
    reason = _reason(exc)
    # The text of an exception can quote the conversation or a key: only its type is logged.
    logger.warning("memory update %s: %s (%s)", row["id"], reason, type(exc).__name__)
    update_id, token = str(row["id"]), str(row["lease_token"])
    with db_session() as conn:
        repo = MemoryUpdatesRepository(conn)
        current = repo.hold(update_id, token)
        if current is None:
            return None
        attempts = int(current["attempts"])
        if reason in _FINAL or attempts >= MAX_ATTEMPTS:
            return repo.finish(update_id, token, error=reason)
        return repo.release(update_id, token, delay_seconds=RETRY_SECONDS * 2 ** (attempts - 1), error=reason)


def process(update_id: str) -> Dict[str, Any]:
    """Run the oldest open update of the memory ``update_id`` writes to, then queue the one after it.

    Args:
        update_id: The update a task was queued for. Another one of the same memory may run instead (they run
            oldest first, one at a time); a task that finds nothing to do ends.

    Returns:
        ``{state}`` and, when an update ran, its ``id`` and the number of files changed.
    """
    with db_session() as conn:
        repo = MemoryUpdatesRepository(conn)
        asked = repo.get(update_id)
        if asked is None:
            return {"state": "gone"}
        user_id, tool_id = asked["user_id"], str(asked["tool_id"])
        row = repo.claim_next(user_id, tool_id)
    if row is None:
        return {"state": "idle"}
    # The claim is committed: whatever goes wrong from here on counts as one of the update's attempts.
    try:
        with db_readonly() as conn:
            _check_wanted(conn, row)
        events.publish_update(row)
        if int(row["attempts"]) > MAX_ATTEMPTS:
            # Every worker that took it died with it.
            with db_session() as conn:
                after = MemoryUpdatesRepository(conn).finish(
                    str(row["id"]), str(row["lease_token"]), error=INTERRUPTED
                )
        else:
            after = _run(row)
    except _NotWanted:
        _drop(row)
        _queue_next(user_id, tool_id)
        return {"state": "not_wanted", "id": str(row["id"])}
    except _LeaseLost:
        after = None
    except Exception as exc:
        after = _failed(row, exc)
    if after is not None:
        events.publish_update(after)
        if after["status"] == "pending" and after.get("error"):
            dispatch(str(after["id"]), countdown=RETRY_SECONDS * 2 ** (int(after["attempts"]) - 1) + 1)
    _queue_next(user_id, tool_id)
    if after is None:
        return {"state": "lost", "id": str(row["id"])}
    return {"state": after["status"], "id": str(row["id"]), "changed": len(after.get("changes") or [])}


def _queue_next(user_id: str, tool_id: str) -> None:
    """Queue the memory's next runnable update, if any; the sweep covers a failure here."""
    try:
        with db_readonly() as conn:
            following = MemoryUpdatesRepository(conn).next_runnable(user_id, tool_id)
    except Exception:
        logger.exception("looking for the next memory update failed; the sweep queues it")
        return
    if following:
        dispatch(following)


def sweep() -> Dict[str, int]:
    """Queue every memory with a runnable update again: a lost task, a dead worker, a due retry."""
    with db_readonly() as conn:
        due = MemoryUpdatesRepository(conn).runnable()
    for update_id in due:
        dispatch(update_id)
    return {"queued": len(due)}


def cleanup() -> Dict[str, int]:
    """Delete finished updates past :data:`RETENTION_DAYS`."""
    with db_session() as conn:
        return {"deleted": MemoryUpdatesRepository(conn).delete_finished(older_than_days=RETENTION_DAYS)}

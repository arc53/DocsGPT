"""The continuation turn: a headless agent turn that answers queued wake events in their conversation.

Body of the ``continue_conversation`` Celery task. It reuses the scheduled
one-time run's machinery: ``run_agent_headless`` with the conversation's agent
(or an agentless chat config) and model, billed to the person whose chat it is
(their allowance, per-call token rows), approval-gated tools denied (headless, no allowlist), and an
appended assistant message.

Rules, in order:

* **Defer while busy.** A streaming generation re-queues the task with a
  backoff. A paused turn leaves events queued until the pause is retired.
* **Dedupe.** Wakes are claimed under the conversation's row lock, one
  continuation at a time; a job's result is taken with a conditional update,
  so a result ``check_job`` or the user's next message took is never repeated.
* **Batch.** Up to eight events go into one turn.
* **Silence.** ``NO_REPLY`` persists nothing and notifies no one.
* **Bounded.** No continuation in conversations auto-resume does not apply to,
  and at most ``AUTO_RESUME_MAX_CONSECUTIVE`` in a row without a user message;
  past that, events wait for the user's next message.

A continuation is a turn like a chat turn: its message is reserved before it
runs and streams as it is written (:mod:`docsgpt.background.live_turn`), so
the open chat shows it, a reload resumes it and Stop ends it; its tool calls
are journaled and its files attached under it, and a slow call may become a
background job (with ``check_job`` to look at it). It stays headless: tools
that need approval are denied.
"""

from __future__ import annotations

import json
import logging
import uuid
from contextlib import nullcontext
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import Connection, text

from docsgpt.background import jobs, wake
from docsgpt.background.context import BackgroundContext, auto_resume_allowed
from docsgpt.background.events import publish_conversation_continued
from docsgpt.background.live_turn import LiveTurn, turn_failure
from docsgpt.core.settings import settings
from docsgpt.error import user_facing_error
from docsgpt.guardrails.config import context_window_limit_of
from docsgpt.llm.llm_creator import ModelNotAvailableError
from docsgpt.quotas.payer import published_access_payer
from docsgpt.storage.db.base_repository import row_to_dict
from docsgpt.storage.db.repositories.agents import agent_row_to_dict
from docsgpt.storage.db.repositories.background_jobs import BackgroundJobsRepository
from docsgpt.storage.db.repositories.conversation_wakes import INTERRUPTED_AFTER_ACTION, ConversationWakesRepository
from docsgpt.storage.db.repositories.conversations import ConversationsRepository, MessageUpdateOutcome
from docsgpt.storage.db.repositories.tool_call_attempts import ToolCallAttemptsRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.workspaces.principal import is_principal_id

logger = logging.getLogger(__name__)

#: Deferral backoff: seconds before the next try, by attempt; the last value repeats.
DEFER_BACKOFF_SECONDS = (5, 10, 20, 40, 60)

#: Deferrals before the task gives up; the background sweep picks the events up later.
MAX_DEFERRALS = 40

#: A message heartbeat younger than this means a generation is running.
ACTIVE_HEARTBEAT_SECONDS = 120

#: Claims older than this belong to a continuation that died.
CLAIM_TTL_SECONDS = 1800


def defer_delay(attempt: int) -> int:
    """Seconds to wait before retrying a deferred continuation."""
    return DEFER_BACKOFF_SECONDS[min(attempt, len(DEFER_BACKOFF_SECONDS) - 1)]


def _generation_state(conn: Connection, conversation_id: str) -> Optional[str]:
    """Return the reason a continuation must wait, or None when the chat is free.

    A pause owns the turn until retirement, including while a decision is
    resuming or an expired pause is waiting for cleanup. Check it first:
    a just-paused turn can still have a fresh heartbeat.
    """
    return conn.scalar(
        text(
            """
            SELECT CASE WHEN EXISTS (
                SELECT 1 FROM pending_tool_state WHERE conversation_id = CAST(:cid AS uuid)
            ) THEN 'paused' WHEN EXISTS (
                SELECT 1 FROM conversation_messages cm
                WHERE cm.conversation_id = CAST(:cid AS uuid)
                  AND cm.status IN ('pending', 'streaming')
                  AND COALESCE((cm.message_metadata->>'last_heartbeat_at')::timestamptz, cm.timestamp)
                      > now() - make_interval(secs => :fresh)
            ) THEN 'streaming' END
            """
        ),
        {"cid": str(conversation_id), "fresh": ACTIVE_HEARTBEAT_SECONDS},
    )


def is_final_job_event(event: Dict[str, Any]) -> bool:
    """Whether a wake carries a job's final result (a watch wake comes while the job still runs)."""
    return (
        event.get("source") in ("job", "lost")
        and bool(event.get("ref_id"))
        and str(event.get("dedupe_key") or "").endswith(":final")
    )


def consecutive_continuations(messages: List[Dict[str, Any]]) -> int:
    """How many continuation messages close the conversation, with no user message after them."""
    count = 0
    for message in reversed(messages):
        if "wake" in (message.get("metadata") or {}):
            count += 1
        else:
            break
    return count


def _claim(conversation_id: str, limit: int) -> Tuple[List[dict], List[dict], Optional[str]]:
    """Claim the conversation's pending wakes, unless another continuation holds some.

    The conversation row lock serializes claimers, so two tasks never run a
    continuation in one conversation at once.

    Returns:
        The wakes, the history used for this claim and any reason to defer.
    """
    with db_session() as conn:
        conn.execute(
            text("SELECT id FROM conversations WHERE id = CAST(:cid AS uuid) FOR UPDATE"),
            {"cid": conversation_id},
        )
        running = conn.execute(
            text(
                "SELECT 1 FROM conversation_wakes WHERE conversation_id = CAST(:cid AS uuid) "
                "AND status = 'claimed' AND claimed_at > now() - make_interval(secs => :ttl) LIMIT 1"
            ),
            {"cid": conversation_id, "ttl": CLAIM_TTL_SECONDS},
        ).fetchone()
        if running is not None:
            return [], [], "busy"
        # An interrupted worker can release its wakes and commit a failed
        # message while this task waits for the lock. Count that turn too.
        messages = ConversationsRepository(conn).get_messages(conversation_id)
        if consecutive_continuations(messages) >= int(settings.AUTO_RESUME_MAX_CONSECUTIVE):
            return [], messages, "capped"
        return ConversationWakesRepository(conn).claim_batch(conversation_id, limit=limit), messages, None


def _take_job_results(wakes: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Take each job event's result for this turn; drop events whose result was delivered another way.

    Returns:
        ``(kept, dropped)``.
    """
    kept: List[Dict[str, Any]] = []
    dropped: List[Dict[str, Any]] = []
    with db_session() as conn:
        jobs_repo = BackgroundJobsRepository(conn)
        for event in wakes:
            if is_final_job_event(event):
                if jobs_repo.claim_delivery(str(event["ref_id"]), "resumed") is None:
                    dropped.append(event)
                    continue
            kept.append(event)
        if dropped:
            ConversationWakesRepository(conn).mark([w["id"] for w in dropped], "superseded")
    return kept, dropped


def _settle(wakes: List[Dict[str, Any]], status: str, *, message_id: Optional[str] = None,
            job_state: Optional[str] = None, error: Optional[str] = None) -> None:
    """Record the outcome on the wakes, and on their jobs' delivery state."""
    with db_session() as conn:
        repo = ConversationWakesRepository(conn)
        wakes = repo.lock_owned(wakes)
        repo.mark([w["id"] for w in wakes], status, message_id=message_id, error=error)
        jobs_repo = BackgroundJobsRepository(conn)
        for event in wakes:
            if not is_final_job_event(event):
                continue
            job_id = str(event["ref_id"])
            if job_state == "pending":
                jobs_repo.release_delivery(job_id, "resumed")
            elif job_state:
                jobs_repo.set_delivery_state(job_id, job_state, from_state="resumed")
            if message_id:
                jobs_repo.set_followup(job_id, message_id)


def _release(conn: Connection, wakes: List[Dict[str, Any]]) -> None:
    """Return inputs only when the interrupted message commits and counts towards the turn cap."""
    repo = ConversationWakesRepository(conn)
    wakes = repo.lock_owned(wakes)
    repo.release([w["id"] for w in wakes])
    jobs_repo = BackgroundJobsRepository(conn)
    for event in wakes:
        if is_final_job_event(event):
            jobs_repo.release_delivery(str(event["ref_id"]), "resumed")


def _agent_config(conn: Connection, conversation: Dict[str, Any], model_id: Optional[str]) -> Optional[dict]:
    """The agent a continuation runs: the conversation's agent, or an agentless chat."""
    agent_id = conversation.get("agent_id")
    if agent_id:
        row = conn.execute(
            text("SELECT * FROM agents WHERE id = CAST(:id AS uuid)"), {"id": str(agent_id)}
        ).fetchone()
        return agent_row_to_dict(row)
    return {
        "id": None,
        "user_id": conversation["user_id"],
        "agent_type": settings.AGENT_NAME,
        "retriever": "classic",
        # The chat's sources were picked per request and are not stored; a
        # continuation answers from the conversation and its tools.
        "chunks": 0,
        "prompt_id": "default",
        "source_id": None,
        "default_model_id": model_id or "",
    }


def continuation_payer(conversation: Dict[str, Any], agent_config: Dict[str, Any]) -> Optional[str]:
    """Who a continuation turn bills: the payer of the chat it carries on.

    A person's conversation bills that person (a teammate chatting with a
    shared or team agent pays for its continuations). A conversation owned by
    a team principal is one that the agent's key, widget or ``/v1`` traffic
    left, so it bills whoever pays for that published access.

    Args:
        conversation: The conversation row (``user_id``).
        agent_config: The agent the turn runs (``user_id``, ``access_payer_id``).

    Returns:
        A person's id, or None when nobody pays (the run is then refused).
    """
    owner = str(conversation["user_id"])
    if not is_principal_id(owner):
        return owner
    return published_access_payer(agent_config)


def continuation_run_kind(conversation: Dict[str, Any]) -> str:
    """What a continuation turn is, as its usage rows record it: the kind of the chat it carries on.

    A conversation that a team agent's key, widget or ``/v1`` traffic left
    (owned by the team's principal) is outside traffic on a published agent.
    Any other is a person's in-app chat, the only kind that resumes: a
    teammate's or grantee's chat is saved as shared usage too, but they pay
    for it as their own chat.

    Args:
        conversation: The conversation row (``user_id``).

    Returns:
        ``published`` or ``chat``.
    """
    if is_principal_id(conversation.get("user_id")):
        return "published"
    return "chat"


def _history(
    messages: List[Dict[str, Any]],
    model_id: Optional[str],
    user_id: str,
    context_window_limit: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """The conversation as a chat turn would replay it, trimmed to the model's window or the agent's limit.

    Returns:
        ``(history, start)``: ``start`` is its ``history_start``. The last
        answer's stored response is left to chain onto only when its own
        history started the same way, and never once turns were trimmed.
    """
    from docsgpt.api.answer.services.compression.types import (
        history_start,
        is_compression_summary_row,
        without_response_id,
        without_unlike_start,
    )
    from docsgpt.utils import limit_chat_history

    history: List[Dict[str, Any]] = []
    for message in messages:
        if not _replayed(message) or is_compression_summary_row(message):
            continue
        if not message.get("prompt") and not message.get("response"):
            continue
        entry: Dict[str, Any] = {"prompt": message.get("prompt") or "", "response": message.get("response") or ""}
        if message.get("thought"):
            entry["thought"] = message["thought"]
        if message.get("tool_calls"):
            entry["tool_calls"] = message["tool_calls"]
        if message.get("metadata"):
            entry["metadata"] = message["metadata"]
        history.append(entry)
    kept = limit_chat_history(history, max_token_limit=context_window_limit, model_id=model_id, user_id=user_id)
    dropped = len(history) - len(kept)
    start = history_start(None, [], dropped)
    if kept and dropped:
        # The provider's transcript still holds the dropped turns: chaining onto it would undo the trim.
        kept[-1] = without_response_id(kept[-1])
    return without_unlike_start(kept, start), start


def _replayed(message: Dict[str, Any]) -> bool:
    """Whether a continuation's history replays the message: a finished one, not a failed or unanswered one."""
    return message.get("status") in (None, "complete")


def _without_link_snapshots(conversation: Dict[str, Any]) -> Dict[str, Any]:
    """The conversation without saved summaries that hold a share link's snapshot, which this history doesn't.

    One that doesn't say holds none: before summaries said so, every question through a link began a chat of its own.
    """
    from docsgpt.api.answer.services.compression.types import NO_SNAPSHOT, without_other_snapshots

    return without_other_snapshots(conversation, NO_SNAPSHOT, unrecorded=True)


def _left_out_turns(conversation: Dict[str, Any], messages: List[Dict[str, Any]]) -> List[str]:
    """Row ids of the turns the history of :func:`_replay` lacks.

    Args:
        conversation: The conversation row (its ``compression_metadata``).
        messages: Its messages, in order.

    Returns:
        The turns left out of the summary it replays, if any, and those after the summary that aren't replayed.
    """
    from docsgpt.api.answer.services.compression.types import (
        is_compression_summary_row,
        latest_usable_compression_point,
        without_partial_summaries,
    )

    replayed = [message if _replayed(message) else {} for message in messages]
    metadata = without_partial_summaries({**conversation, "queries": replayed}).get("compression_metadata") or {}
    points = metadata.get("compression_points") if metadata.get("is_compressed") else None
    point = latest_usable_compression_point(points) or {}
    covered = point.get("query_index")
    covered = covered if isinstance(covered, int) else -1
    lacks = {str(turn) for turn in point.get("excluded_failed") or []}
    return [
        str(message["id"])
        for index, message in enumerate(messages)
        if message.get("id")
        and not is_compression_summary_row(message)
        and (str(message["id"]) in lacks if index <= covered else not _replayed(message))
    ]


def _replay(
    conversation: Dict[str, Any],
    messages: List[Dict[str, Any]],
    model_id: Optional[str],
    user_id: str,
    context_window_limit: Optional[int] = None,
) -> Tuple[Optional[str], List[Dict[str, Any]], Optional[str]]:
    """The compressed summary and the history a chat turn would replay.

    A conversation with a saved compression point replays its summary (in the
    system prompt) and only the turns after the point, as ``/stream`` does;
    replaying the raw history instead sent a continuation several times the
    context of the chat turns around it. No compression is run here.

    Args:
        conversation: The conversation row (its ``compression_metadata``).
        messages: Its messages, in order.
        model_id: The model the turn runs on.
        user_id: The conversation's owner.
        context_window_limit: The agent's context limit, which the history
            is trimmed to when set.

    Returns:
        ``(summary, history, start)``: ``summary`` is None when no usable
        point exists; ``start`` is the history's ``history_start``.
    """
    from docsgpt.api.answer.services.compression.service import CompressionService
    from docsgpt.api.answer.services.compression.types import (
        latest_usable_compression_point,
        without_partial_summaries,
        without_unlike_chain,
    )

    # The last answer's stored transcript may hold a turn this history lacks, or lack one it replays.
    left_out = _left_out_turns(conversation, messages)
    messages = without_unlike_chain(messages, left_out)
    # A summary may lack a failed turn, unless this history would replay the turn.
    replayed = [message if _replayed(message) else {} for message in messages]
    conversation = without_partial_summaries({**conversation, "queries": replayed})
    metadata = conversation.get("compression_metadata") or {}
    if not (metadata.get("is_compressed") and latest_usable_compression_point(metadata.get("compression_points"))):
        return None, *_history(messages, model_id, user_id, context_window_limit)
    summary, recent = CompressionService(llm=None, model_id=model_id or "").get_compressed_context(
        {**conversation, "queries": messages}
    )
    return summary or None, *_history(recent, model_id, user_id, context_window_limit)


def _last_model(messages: List[Dict[str, Any]]) -> Optional[str]:
    """The model the conversation last used: the continuation answers with the same one."""
    for message in reversed(messages):
        if message.get("model_id"):
            return str(message["model_id"])
    return None


def continue_conversation_body(conversation_id: str, attempt: int = 0) -> Dict[str, Any]:
    """Run one continuation turn for a conversation's queued events.

    Args:
        conversation_id: The conversation.
        attempt: Deferrals so far.

    Returns:
        A summary for the task result: ``state`` and details.
    """
    if attempt == 0:
        wake.clear_scheduled(conversation_id)
    with db_readonly() as conn:
        conversation = conn.execute(
            text("SELECT * FROM conversations WHERE id = CAST(:id AS uuid)"), {"id": conversation_id}
        ).fetchone()
        conversation = row_to_dict(conversation) if conversation is not None else None
        if conversation is None:
            return {"state": "gone"}
        user_id = conversation["user_id"]
        busy = _generation_state(conn, conversation_id)
        if busy == "paused":
            # Retirement schedules the queued events. The sweep covers a missed signal.
            return {"state": "paused"}
        allowed = auto_resume_allowed(conn, conversation_id, user_id)
    if not allowed:
        # Job results stay deliverable to check_job and the user's next message.
        _drop_pending(conversation_id)
        return {"state": "not_allowed"}
    if busy:
        return _defer(conversation_id, attempt, "a generation is running")
    wakes, messages, blocked = _claim(conversation_id, wake.MAX_BATCH)
    if blocked == "capped":
        logger.info("continuation cap reached in %s; events wait for the user", conversation_id)
        return {"state": "capped"}
    if blocked == "busy":
        return _defer(conversation_id, attempt, "another continuation is running")
    if not wakes:
        return {"state": "idle"}
    wakes, dropped = _take_job_results(wakes)
    if not wakes:
        return {"state": "superseded", "dropped": len(dropped)}

    from docsgpt.agents.tool_executor import defer_journal_parent, release_journal_parent

    # The turn's message is written after the turn; its calls are journaled under this id meanwhile.
    message_id = str(uuid.uuid4())
    defer_journal_parent(message_id)
    try:
        return _answer(conversation, messages, wakes, message_id)
    finally:
        release_journal_parent(message_id)


def _answer(conversation: Dict[str, Any], messages: List[Dict[str, Any]], wakes: List[Dict[str, Any]],
            message_id: str) -> Dict[str, Any]:
    """Run the turn for the claimed wakes and deliver its answer as ``message_id`` (or stay silent).

    The message is written while the turn runs (:class:`LiveTurn`), so the
    chat shows it working and can stop it. A model refusal or interrupted
    answer stays visible. If reservation fails the message is appended at the end.
    """
    conversation_id = str(conversation["id"])
    user_id = conversation["user_id"]
    live = LiveTurn.open(conversation, message_id, prompt=wake.render_events(wakes), metadata=_wake_metadata(wakes))
    try:
        outcome = _run_turn(conversation, messages, wakes, message_id=message_id, live=live)
    except ModelNotAvailableError as exc:
        logger.exception("continuation turn failed in %s", conversation_id)
        return _say_model_unavailable(conversation, wakes, exc, message_id=message_id, live=live)
    except Exception as exc:
        from docsgpt.core.run_budget import is_budget_exhausted

        if is_budget_exhausted(exc) and not getattr(exc, "stops_run", False):
            outcome = live.partial_outcome() if live is not None else {}
            outcome.update({"error_type": "TimeLimit", "error": "Stopped: time limit."})
        else:
            from docsgpt.quotas.service import QuotaExceededError

            if isinstance(exc, QuotaExceededError):
                logger.info("continuation in %s skipped: quota exhausted", conversation_id)
            else:
                logger.exception("continuation turn failed in %s", conversation_id)
            if live is not None:
                live.discard()
            # The results stay deliverable: check_job or the user's next message takes them.
            _settle(wakes, "failed", job_state="pending", error=str(exc)[:500])
            return {"state": "failed", "error": type(exc).__name__}

    answer = (outcome.get("answer") or "").strip()
    stopped = bool(outcome.get("stopped")) or (live is not None and live.stopped())
    from docsgpt.quotas.run_limits import RUN_LIMIT_ERROR_TYPES

    # A stop by a limit fails like a refusal before the run: its results wait for the next turn.
    limit_stop = outcome.get("error_type") in RUN_LIMIT_ERROR_TYPES
    progress = bool(outcome.get("tool_calls") or outcome.get("steps_completed"))
    interrupted = (
        outcome.get("error_type") == "stream_error"
        and not outcome.get("guardrail_blocked")
        and (progress or outcome.get("buffered_tool_input"))
    )
    if not stopped and outcome.get("error_type") not in (None, "TimeLimit") and (
        (not answer and not interrupted) or limit_stop
    ):
        if live is not None:
            live.discard()
        _settle(wakes, "failed", job_state="pending", error=str(outcome.get("error") or "")[:500])
        return {"state": "failed", "error": outcome.get("error_type")}
    deferred_or_failed = outcome.get("budget_deferred") or outcome.get("error_type")
    if not stopped and not deferred_or_failed and wake.is_no_reply(answer):
        if live is not None:
            live.discard()
        _settle(wakes, "suppressed", job_state="suppressed")
        wake.schedule_pending(conversation_id)
        return {"state": "suppressed", "events": len(wakes)}

    failure = turn_failure(outcome, stopped=stopped)
    # A fresh turn cannot deduplicate calls from the failed turn's journal.
    # Only replay events automatically if no tool or workflow step ran.
    retry = (
        failure.get("error_code") == "stream_error"
        and not progress
        and not outcome.get("budget_deferred")
    )
    if failure and not retry:
        reason = INTERRUPTED_AFTER_ACTION if interrupted and progress else failure["error"]
        _settle(wakes, "failed", job_state="pending", error=reason)

    def release_inputs(conn: Connection) -> None:
        _release(conn, wakes)

    on_saved = release_inputs if retry else None
    save_error = "the continuation's message could not be saved"
    if live is None:
        try:
            row = _append(conversation, wakes, outcome, message_id=message_id, failure=failure, on_saved=on_saved)
        except Exception:
            if not retry:
                raise
            logger.exception("continuation %s: appending its interrupted message failed", message_id)
            _settle(wakes, "failed", job_state="pending", error=save_error)
            return {"state": "failed"}
        message_id = str(row["id"])
    else:
        metadata = {**_responses_metadata(outcome), **_wake_metadata(wakes)}
        saved = live.finish(outcome, metadata=metadata, stopped=stopped, on_saved=on_saved)
        if saved is not MessageUpdateOutcome.UPDATED:
            if saved is not MessageUpdateOutcome.NOT_FOUND:
                # The save failed: take the half-written row out (the reconciler fails it if this can't).
                live.discard()
            if not failure or retry:
                _settle(wakes, "failed", job_state="pending", error=save_error)
            return {"state": "superseded_by_user" if saved is MessageUpdateOutcome.NOT_FOUND else "failed"}
    _link_turn(message_id, outcome)
    if not failure:
        _settle(wakes, "delivered", message_id=message_id)
    publish_conversation_continued(user_id, conversation_id, message_id, wakes[0].get("source") or "job")
    if stopped:
        # The user ended this turn: nothing it started may carry it on.
        from docsgpt.background.service import stop_turn_jobs

        try:
            stop_turn_jobs(conversation_id, message_id, str(user_id))
        except Exception:
            logger.exception("continuation %s: stopping its background jobs failed", message_id)
        return {"state": "stopped", "message_id": message_id, "events": len(wakes)}
    if outcome.get("budget_deferred"):
        try:
            defer_round(conversation, message_id)
        except Exception:
            logger.exception("continuation %s: deferring the next round failed", message_id)
        return {"state": "deferred", "message_id": message_id, "events": len(wakes)}
    if failure:
        # Wakes that arrived during the run are still owed a turn.
        wake.schedule_pending(conversation_id)
        return {"state": "failed", "message_id": message_id, "error": outcome["error_type"]}
    _notify(conversation, wakes, answer)
    wake.schedule_pending(conversation_id)
    return {"state": "delivered", "message_id": message_id, "events": len(wakes)}


def _say_model_unavailable(
    conversation: Dict[str, Any],
    wakes: List[Dict[str, Any]],
    exc: ModelNotAvailableError,
    *,
    message_id: str,
    live: Optional[LiveTurn],
) -> Dict[str, Any]:
    """Leave the failed turn in the chat when its model is unavailable, worded as a refused chat turn is.

    No other model answers in its place, and only the user can choose one.
    The results stay deliverable to their next message.

    Args:
        conversation: The conversation row.
        wakes: The claimed wakes.
        exc: The refusal. Its text can name a custom model, so it never reaches the chat.
        message_id: The id the turn's message is written under.
        live: The reserved message, or None to append one.

    Returns:
        The task result: ``failed``, or ``superseded_by_user`` when the user removed the message meanwhile.
    """
    from docsgpt.api.answer.services.conversation_service import TERMINATED_RESPONSE_PLACEHOLDER

    _settle(wakes, "failed", job_state="pending", error=str(exc)[:500])
    public = user_facing_error(exc)
    failure = {"error": public.message, "error_code": public.code}
    outcome = {"answer": TERMINATED_RESPONSE_PLACEHOLDER}
    if live is None:
        _append(conversation, wakes, outcome, message_id=message_id, failure=failure)
    else:
        saved = live.finish(outcome, metadata={**_wake_metadata(wakes), **failure})
        if saved is MessageUpdateOutcome.NOT_FOUND:
            return {"state": "superseded_by_user"}
        if saved is not MessageUpdateOutcome.UPDATED:
            live.discard()
            return {"state": "failed", "error": type(exc).__name__}
    publish_conversation_continued(
        conversation["user_id"], str(conversation["id"]), message_id, wakes[0].get("source") or "job"
    )
    return {"state": "failed", "message_id": message_id, "error": type(exc).__name__}


def defer_round(conversation: Dict[str, Any], message_id: str) -> None:
    """Queue one durable wake and use the normal deferral path after saving."""
    with db_session() as conn:
        ConversationWakesRepository(conn).enqueue(
            user_id=str(conversation["user_id"]), conversation_id=str(conversation["id"]),
            source="continuation", ref_id=message_id, title="Continue unfinished work",
            body="The previous round saved its progress at its time budget. Continue the unfinished request. "
                 "Use the saved results; do not repeat completed tool calls.",
            payload=None, dedupe_key=f"round:{message_id}",
        )
    _defer(str(conversation["id"]), 0, "round budget reached")


def _drop_pending(conversation_id: str) -> None:
    """Retire the queued events of a conversation auto-resume does not apply to."""
    with db_session() as conn:
        conn.execute(
            text(
                "UPDATE conversation_wakes SET status = 'suppressed', error = 'auto-resume does not apply', "
                "delivered_at = now() WHERE conversation_id = CAST(:cid AS uuid) AND status = 'pending'"
            ),
            {"cid": conversation_id},
        )


def _defer(conversation_id: str, attempt: int, reason: str) -> Dict[str, Any]:
    if attempt + 1 >= MAX_DEFERRALS:
        logger.info("continuation for %s gave up deferring (%s); the sweep retries later", conversation_id, reason)
        return {"state": "gave_up"}
    wake.schedule_continuation(conversation_id, countdown=defer_delay(attempt), attempt=attempt + 1)
    return {"state": "deferred", "reason": reason}


def _run_turn(
    conversation: Dict[str, Any],
    messages: List[Dict[str, Any]],
    wakes: List[Dict[str, Any]],
    *,
    message_id: str,
    live: Optional[LiveTurn] = None,
):
    """Run the headless turn as ``message_id`` and return its outcome (``run_agent_headless``'s dict).

    The turn gets a background context of its own, so a slow call becomes a
    job (reporting back to this message) instead of holding the worker. With
    ``live`` its events stream to the chat and the user's Stop ends it.
    """
    from docsgpt.agents.headless_runner import run_agent_headless

    user_id = conversation["user_id"]
    model_id = _last_model(messages)
    with db_readonly() as conn:
        agent_config = _agent_config(conn, conversation, model_id)
    if agent_config is None:
        raise LookupError("the conversation's agent no longer exists")
    conversation = _without_link_snapshots(conversation)
    query = wake.render_events(wakes)
    summary, history, start = _replay(
        conversation, messages, model_id, user_id, context_window_limit_of(agent_config.get("config"))
    )
    agent_id = agent_config.get("id")
    background = BackgroundContext(
        user_id=str(user_id),
        conversation_id=str(conversation["id"]),
        origin_message_id=message_id,
        agent_id=str(agent_id) if agent_id else None,
        continuation=True,
    )
    from docsgpt.core.run_budget import run_budget

    # Workflow nodes can't defer mid-graph, so a workflow runs unbounded.
    if (agent_config.get("agent_type") or "").strip() == "workflow":
        budget = nullcontext()
    else:
        # A call in flight at the round deadline finishes; only the task's time limit cuts it.
        save_by = settings.CONTINUATION_RUN_TIMEOUT - 30
        budget = run_budget(min(570, save_by), hard=save_by)
    with budget:
        return run_agent_headless(
            agent_config,
            query,
            tool_allowlist=[],
            model_id_override=model_id,
            endpoint="continuation",
            chat_history=history,
            compressed_summary=summary,
            excluded_failed=_left_out_turns(conversation, messages),
            history_start=start,
            conversation_id=str(conversation["id"]),
            request_id=str(uuid.uuid4()),
            trace_user_id=user_id,
            # It carries on the chat's run, so the chat's payer pays, though it runs as the agent's owner.
            payer=continuation_payer(conversation, agent_config),
            run_kind=continuation_run_kind(conversation),
            team_id=str(conversation["team_id"]) if conversation.get("team_id") else None,
            message_id=message_id,
            background=background,
            on_event=live.event if live is not None else None,
            should_stop=live.stopped if live is not None else None,
        )


#: Characters of an event's detail the chat's event row shows.
EVENT_DETAIL_CHARS = 280

#: Keys of a job's JSON result that say what happened, in the order they are preferred.
_RESULT_KEYS = ("error", "stdout_tail", "text", "result", "summary", "message", "content")


def _job_detail(result: Any) -> str:
    """What a finished job produced, in a line or two: its error, the end of its output, or its text."""
    if not isinstance(result, str) or not result.strip():
        return ""
    try:
        data = json.loads(result)
    except ValueError:
        return result
    if isinstance(data, dict):
        for key in _RESULT_KEYS:
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                if key == "stdout_tail":
                    # The last lines a run printed carry its outcome ("DONE: 7 batches").
                    return "\n".join([line for line in value.splitlines() if line.strip()][-3:])
                return value
        return ""
    return result


def _event_view(wake_row: Dict[str, Any], jobs_by_id: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """An event as the chat's event row shows it: a label, a status and a short detail, never the model's text.

    The wake's title and body are written for the model (tool ids, job ids,
    instructions); this is what a person reads instead. The detail comes from
    the event's data, which passed the guardrails when it was queued.
    """
    from docsgpt.notifications.kinds import plain_preview, user_title

    source = wake_row.get("source")
    payload = wake_row.get("payload") if isinstance(wake_row.get("payload"), dict) else {}
    view: Dict[str, Any] = {}
    if source in ("job", "lost"):
        job = jobs_by_id.get(str(wake_row.get("ref_id"))) or {}
        words = str(job.get("action_name") or "").replace("_", " ").strip()
        view["label"] = words[:1].upper() + words[1:]
        if job.get("status"):
            view["status"] = str(job["status"])
        detail = _job_detail(payload.get("result"))
    else:
        view["label"] = user_title(wake_row.get("title"))
        if source == "approval":
            detail = payload.get("comment") or ""
        else:
            detail = payload.get("summary") or payload.get("error") or ""
    detail = plain_preview(str(detail), EVENT_DETAIL_CHARS) if detail else ""
    if detail:
        view["detail"] = detail
    return {key: value for key, value in view.items() if value}


def _wake_metadata(wakes: List[Dict[str, Any]]) -> Dict[str, Any]:
    """``message_metadata.wake``: the event that woke the turn; ``wakes`` lists them all when batched.

    Each entry carries the routing fields and the event as a person reads it
    (``label``, ``status``, ``detail``; see :func:`_event_view`).
    """
    job_ids = [str(w["ref_id"]) for w in wakes if w.get("source") in ("job", "lost") and w.get("ref_id")]
    jobs_by_id: Dict[str, Dict[str, Any]] = {}
    if job_ids:
        try:
            with db_readonly() as conn:
                repo = BackgroundJobsRepository(conn)
                jobs_by_id = {job_id: repo.get(job_id) or {} for job_id in job_ids}
        except Exception:
            logger.exception("reading the jobs behind a continuation's events failed")
    entries = [
        {
            "source": w.get("source"),
            "ref_id": w.get("ref_id"),
            "dedupe_key": w.get("dedupe_key"),
            **_event_view(w, jobs_by_id),
        }
        for w in wakes
    ]
    metadata: Dict[str, Any] = {"wake": entries[0], "continuation": True}
    if len(entries) > 1:
        metadata["wakes"] = entries
    files = _job_artifacts(wakes, jobs_by_id)
    if files:
        metadata["job_artifacts"] = files
    return metadata


def _job_artifacts(wakes: List[Dict[str, Any]], jobs_by_id: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The files the batch's finished jobs wrote, once each, so the reply shows them under it.

    Metadata, not a tool-call entry: the chat renders it, and it is never replayed to the model.
    """
    files: List[Dict[str, Any]] = []
    seen = set()
    for event in wakes:
        if not is_final_job_event(event):
            continue
        for entry in wake.job_files(jobs_by_id.get(str(event["ref_id"])) or {}):
            if entry["id"] not in seen:
                seen.add(entry["id"])
                files.append(entry)
    return files


#: Keys of a turn's agent metadata a continuation message keeps (as a chat turn stores them).
_RESPONSES_METADATA_KEYS = (
    "response_id", "response_chain_key", "excluded_failed", "history_start", "responses_state", "usage",
    "compression_epoch",
)


def _responses_metadata(outcome: Dict[str, Any]) -> Dict[str, Any]:
    """The Responses continuity a headless turn reported, for its message's metadata.

    A workflow turn that stopped at an Ask a Person step also keeps the
    request it waits on (``person_request``), so the chat draws its card on reload.
    """
    reported = outcome.get("metadata")
    kept = (
        {key: reported[key] for key in _RESPONSES_METADATA_KEYS if reported.get(key) is not None}
        if isinstance(reported, dict)
        else {}
    )
    if isinstance(outcome.get("waiting"), dict):
        kept["person_request"] = outcome["waiting"]
    return kept


def _append(
    conversation: Dict[str, Any], wakes: List[Dict[str, Any]], outcome: Dict[str, Any], *, message_id: str,
    failure: Dict[str, Any],
    on_saved: Optional[Callable[[Connection], None]] = None,
) -> Dict[str, Any]:
    """Append the continuation as an assistant turn; its prompt is the event text, marked as not the user's.

    Args:
        conversation: The conversation row.
        wakes: The events the turn answers.
        outcome: What the turn produced.
        message_id: The id the message is written under.
        failure: The ``error`` and ``error_code`` of a refused or interrupted turn, or an empty mapping.
        on_saved: Update the turn's inputs in the same transaction as the appended row.

    Returns:
        The message row.
    """
    with db_session() as conn:
        row = ConversationsRepository(conn).append_message(
            str(conversation["id"]),
            {
                "id": message_id,
                "prompt": wake.render_events(wakes),
                "response": outcome.get("answer") or "",
                "thought": outcome.get("thought") or "",
                "sources": outcome.get("sources") or [],
                "tool_calls": outcome.get("tool_calls") or [],
                "model_id": outcome.get("model_id"),
                # The turn's Responses state (response id, reasoning) beside
                # the wake: without it the user's next turn cannot chain onto
                # this one and resends the whole history.
                "status": "failed" if failure else "complete",
                "metadata": {**_responses_metadata(outcome), **_wake_metadata(wakes), **failure},
            },
        )
        if on_saved is not None:
            on_saved(conn)
        return row


def _link_turn(message_id: str, outcome: Dict[str, Any]) -> None:
    """Link what the turn did before its message existed: its journal rows, and the jobs that already ended.

    A call the turn handed off reports to this message; one that finished
    before the message was written could not show its outcome on it, so it
    is shown now. Never raises: the answer is delivered either way.
    """
    calls = [c for c in outcome.get("tool_calls") or [] if isinstance(c, dict)]
    keys = [f"{message_id}:{c['call_id']}" for c in calls if c.get("call_id")]
    job_ids = [str(c["job_id"]) for c in calls if c.get("job_id")]
    try:
        with db_session() as conn:
            ToolCallAttemptsRepository(conn).attach_message(keys, message_id)
            ConversationsRepository(conn).confirm_executed_tool_calls(message_id)
            repo = BackgroundJobsRepository(conn)
            for job_id in job_ids:
                job = repo.get(job_id)
                if job and job.get("status") != "working" and str(job.get("origin_message_id")) == message_id:
                    jobs.patch_origin_entry(conn, job)
    except Exception:
        logger.exception("continuation %s: linking its tool calls failed", message_id)


def _job_label(job_id: Optional[str]) -> str:
    """A job's action as a person reads it (``run_code`` -> "Run code"), or "" when unknown."""
    if not job_id:
        return ""
    try:
        with db_readonly() as conn:
            job = BackgroundJobsRepository(conn).get(str(job_id))
    except Exception:
        logger.debug("reading a job for its notification label failed", exc_info=True)
        return ""
    words = str((job or {}).get("action_name") or "").replace("_", " ").strip()
    return words[:1].upper() + words[1:]


def _notify_title(conversation: Dict[str, Any], first: Dict[str, Any]) -> str:
    """The notification's title: what a person calls the event, never a tool's internal name.

    A job's wake title names it for the model (``code_executor.run_code
    finished``); the user gets the conversation's name, else the action in
    words. Other events keep their title (a monitor's description).
    """
    from docsgpt.notifications.kinds import user_title

    if first.get("source") in ("job", "lost"):
        name = str(conversation.get("name") or "").strip()
        return name or _job_label(first.get("ref_id"))
    return user_title(first.get("title"))


def _notify(conversation: Dict[str, Any], wakes: List[Dict[str, Any]], answer: str) -> None:
    from docsgpt.notifications.kinds import plain_preview
    from docsgpt.notifications.notify import notify_user

    first = wakes[0]
    title = _notify_title(conversation, first)
    if len(wakes) > 1:
        title = f"{title} (+{len(wakes) - 1} more)" if title else f"+{len(wakes) - 1} more"
    notify_user(
        user_id=conversation["user_id"],
        conversation_id=str(conversation["id"]),
        kind=str(first.get("source") or "job"),
        title=title[:200],
        body=plain_preview(answer),
        url=f"/c/{conversation['id']}",
    )

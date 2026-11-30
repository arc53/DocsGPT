"""Carrying a paused unattended run on once its tool request is settled: the body of ``resume_tool_request``.

The answer side enqueues ``resume_tool_request(request_id)`` after an answer,
a cancel or an expiry of a ``tool`` request commits (``service._resume``). In
order:

1. **Check.** The request is a settled ``tool`` request; its ``details`` name
   the pause (``pause_id``) and the call (``call_id``).
2. **Claim.** ``AgentRunPausesRepository.claim`` moves the pause from
   ``waiting`` to ``resuming`` only while it still waits on that call: a
   double enqueue, a redelivered task or a stale request resumes nothing twice.
3. **Decide.** ``approve`` approves the call, as the person who answered;
   ``deny`` denies it, with their comment; no answer in time or a cancel
   denies it with a sentence the model reads (:data:`NOT_ANSWERED`,
   :data:`CANCELLED`), recorded as nobody's decision.
4. **Next call.** Another gated call of the same model turn still undecided:
   the pause goes back to ``waiting`` on it and a request asks about it
   (one request per call, in the order the model made them).
5. **Walk on.** Every call decided: the payer is checked as for a waiting
   workflow run (``resume._payer_stop``), then ``run_agent_headless`` rebuilds
   the agent and carries the turn on through ``gen_continuation`` with the
   decisions (``tool_resume``), billing as the run started. A later gated
   call asks again (a new pause).
6. **Deliver.** A scheduled run finishes its ``schedule_runs`` row
   (``finish_resumed_scheduled_run``: output before and after, tokens added,
   the failure count and events as for any run). A team agent's key run gets
   the rest as a new message in its conversation. A webhook run's rest is
   its execution trace (source ``webhook``, the task id as request id):
   nothing calls the caller back. Then the pause is deleted.

Crash safety: the task is ``acks_late`` with no retries and the claim makes it
at most once. A worker that dies after the claim leaves the pause
``resuming``: a redelivered task loses the claim, and the minute sweep deletes
the pause an hour later, or once the longest time limit a resume runs under has
passed (``reap_pauses``, ``stuck_resume_seconds``), ending a scheduled run's row as
failed. An approved tool may or may not have run by then; its
``tool_call_attempts`` row says which. Nothing runs twice.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from celery.exceptions import SoftTimeLimitExceeded

from docsgpt.person_requests import tool_pause
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.agent_run_pauses import AgentRunPausesRepository
from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository
from docsgpt.storage.db.session import db_readonly, db_session

logger = logging.getLogger(__name__)

#: What the model reads for a call nobody approved in time, and for one whose request was cancelled.
NOT_ANSWERED = "Not run: nobody approved this action in time."
CANCELLED = "Not run: the request to approve this action was cancelled."
#: ... and for one nobody could be asked about.
NOBODY_ASKED = "Not run: nobody could be asked to approve this action."

#: The endpoint the rest of a run records, by trigger.
_ENDPOINTS = {"schedule": "schedule", "webhook": "webhook", "api": "tool_resume"}

#: Why the rest of a run did not go on (the scheduled run's ``error_type``), and its sentence.
RESUME_FAILED = "resume_failed"
#: The rest ran past its trigger's time limit (``tasks.resume_time_limits``).
TIMED_OUT = "timeout"
_SENTENCE = {
    "payer_left": "The person who pays for this run can no longer pay for it, so the run stopped after the answer.",
    "payer_out_of_allowance": (
        "The person who pays for this run is out of allowance, so the run stopped after the answer."
    ),
    RESUME_FAILED: "The run could not go on after the answer.",
    TIMED_OUT: "The run went on after the answer but ran out of time.",
}

#: Why a run whose agent was deleted while it waited ends (``stop_for_deleted_agent``).
AGENT_DELETED = "The agent was deleted while this run waited for an approval."

#: A pause a resume claimed and never finished, and one whose request was never made, are deleted after these.
#: The first is a floor: a resume may run as long as its trigger's time limit (:func:`stuck_resume_seconds`).
STUCK_RESUME_SECONDS = 3600
ORPHAN_PAUSE_SECONDS = 3600
#: How long past the longest hard time limit a resume runs under its pause is left before it counts as stuck.
STUCK_RESUME_MARGIN_SECONDS = 600
#: The triggers a resume's time limit is chosen by (``tasks.resume_time_limits``).
_TRIGGERS = ("app", "schedule", "webhook", "api")


def stuck_resume_seconds() -> int:
    """How long a ``resuming`` pause is left untouched before its resume counts as dead.

    A resume runs under its trigger's time limit (``tasks.resume_time_limits``),
    which the settings can raise past an hour. A pause is only taken for dead
    once the longest of them, hard limit included, has passed with a margin;
    never sooner than :data:`STUCK_RESUME_SECONDS`.

    Returns:
        Seconds.
    """
    from docsgpt.api.user.tasks import resume_time_limits

    longest = max(resume_time_limits(trigger)["time_limit"] for trigger in _TRIGGERS)
    return max(STUCK_RESUME_SECONDS, longest + STUCK_RESUME_MARGIN_SECONDS)


def _skipped(reason: str, **extra: Any) -> dict:
    return {"resumed": False, "reason": reason, **extra}


def decision_of(request: dict) -> Dict[str, Any]:
    """The decision a settled tool request stands for.

    Returns:
        ``{decision, status, by?, at?, comment?, denial?}``: ``approved`` only for the ``approve`` answer.
    """
    status = request.get("status")
    if status == "answered":
        approved = request.get("answer") == tool_pause.APPROVE
        decided = {
            "decision": "approved" if approved else "denied",
            "status": status,
            "by": request.get("answered_by"),
            "at": request.get("answered_at"),
        }
        if request.get("comment") and not approved:
            decided["comment"] = request["comment"]
        return decided
    return {"decision": "denied", "status": status, "denial": CANCELLED if status == "cancelled" else NOT_ANSWERED}


def resume_tool_run(request_id: str) -> dict:
    """Carry a paused unattended run on, now that the tool request about one of its calls is settled.

    Args:
        request_id: The settled ``tool`` request.

    Returns:
        ``{resumed: True, status, waiting?}`` when the run went on (``status``:
        ``completed``, ``failed`` or ``waiting`` again); ``{resumed: False,
        waiting: <request id>}`` when the next call of the same turn is asked
        about; ``{resumed: False, ended: <reason>}`` when the run ended without
        going on; else ``{resumed: False, reason}``: ``not_found``,
        ``not_a_tool_request``, ``request_open``, ``already_resumed``.
    """
    if not looks_like_uuid(str(request_id or "")):
        return _skipped("not_found")
    with db_readonly() as conn:
        request = PersonRequestsRepository(conn).get(str(request_id))
    if request is None:
        return _skipped("not_found")
    if request.get("kind") != "tool":
        return _skipped("not_a_tool_request")
    if request.get("status") == "open":
        return _skipped("request_open")
    details = request.get("details") or {}
    pause_id, call_id = str(details.get("pause_id") or ""), str(details.get("call_id") or "")
    with db_session() as conn:
        claimed = AgentRunPausesRepository(conn).claim(pause_id, call_id)
    if claimed is None:
        return _skipped("already_resumed")
    try:
        return _go_on(claimed, request)
    except SoftTimeLimitExceeded:
        logger.warning("Resuming the paused run of request %s ran past its time limit", request_id)
        if _release(str(claimed["id"])):
            _end(claimed.get("state") or {}, TIMED_OUT)
        return {"resumed": False, "ended": TIMED_OUT}
    except Exception:
        logger.exception("Resuming the paused run of request %s failed", request_id)
        if _release(str(claimed["id"])):
            _end(claimed.get("state") or {}, RESUME_FAILED)
        return {"resumed": False, "ended": RESUME_FAILED}


def _go_on(claimed: dict, request: dict) -> dict:
    """Record the decision, ask about the turn's next gated call or carry the run on."""
    pause_id = str(claimed["id"])
    state = dict(claimed.get("state") or {})
    decisions = dict(state.get("decisions") or {})
    decisions[str((request.get("details") or {}).get("call_id"))] = decision_of(request)
    state["decisions"] = decisions
    rest = tool_pause.undecided(state)
    if rest:
        following = rest[0]
        with db_session() as conn:
            AgentRunPausesRepository(conn).rearm(pause_id, current_call_id=str(following["call_id"]), state=state)
        try:
            asked = tool_pause.ask_about_call(state, pause_id, following)
        except Exception:
            logger.exception("asking about the next call of pause %s failed; its calls are denied", pause_id)
            with db_session() as conn:
                reclaimed = AgentRunPausesRepository(conn).claim(pause_id, str(following["call_id"]))
            if reclaimed is None:
                return _skipped("already_resumed")
            for call in rest:
                decisions[str(call["call_id"])] = {"decision": "denied", "status": "unasked", "denial": NOBODY_ASKED}
        else:
            tool_pause._link(pause_id, str(asked["id"]))
            return {"resumed": False, "waiting": str(asked["id"])}
    return _carry_on(pause_id, state)


def _carry_on(pause_id: str, state: dict) -> dict:
    """Check the payer, run the rest of the turn with every decision, deliver it, drop the pause."""
    from docsgpt.person_requests.resume import _payer_stop

    stop = _payer_stop({**state, "workflow_owner_id": state.get("owner_id")})
    if stop is not None:
        if _release(pause_id):
            _end(state, stop)
        return {"resumed": False, "ended": stop}
    state["_pause_id"] = pause_id
    outcome = _run(state)
    if outcome is None:
        return {"resumed": False, "ended": state.get("_ended") or RESUME_FAILED}
    if _release(pause_id):
        _deliver(state, outcome)
    else:
        # The sweep took the pause while the rest was still going, and ended the run then: not recorded twice.
        logger.warning("pause %s was reaped while its resume ran; the rest is not recorded again", pause_id)
    result: Dict[str, Any] = {"resumed": True, "status": _status(outcome)}
    if isinstance(outcome.get("waiting"), dict):
        result["waiting"] = outcome["waiting"].get("id")
    return result


def _status(outcome: dict) -> str:
    if isinstance(outcome.get("waiting"), dict):
        return "waiting"
    return "failed" if outcome.get("error") else "completed"


def tool_resume_of(state: dict) -> Dict[str, Any]:
    """What ``run_agent_headless`` carries the turn on with: the decisions as actions, who made each, the denials."""
    from docsgpt.agents.tool_decisions import ToolDecider

    actions, deciders, denials = [], {}, {}
    for call_id, decided in (state.get("decisions") or {}).items():
        action = {"call_id": call_id, "decision": decided.get("decision") or "denied"}
        if decided.get("comment"):
            action["comment"] = decided["comment"]
        actions.append(action)
        if decided.get("by"):
            at = decided.get("at")
            if isinstance(at, str):
                at = datetime.fromisoformat(at)
            deciders[call_id] = ToolDecider.for_resume(by_api_key=False, user_id=str(decided["by"]), at=at)
        if decided.get("denial"):
            denials[call_id] = decided["denial"]
    return {"state": state, "actions": actions, "deciders": deciders, "denials": denials}


def _agent_config(state: dict) -> Optional[dict]:
    """The agent the rest runs as, while it exists."""
    from sqlalchemy import text

    from docsgpt.storage.db.repositories.agents import agent_row_to_dict

    agent_id = state.get("agent_id")
    if not agent_id or not looks_like_uuid(str(agent_id)):
        return None
    with db_readonly() as conn:
        row = conn.execute(text("SELECT * FROM agents WHERE id = CAST(:id AS uuid)"), {"id": str(agent_id)}).fetchone()
    return dict(agent_row_to_dict(row)) if row is not None else None


def _run(state: dict) -> Optional[dict]:
    """The rest of the run through ``run_agent_headless``; None when it could not run (the run then ended)."""
    from docsgpt.agents.headless_runner import run_agent_headless
    from docsgpt.quotas.agent_limits import AgentLimitExceededError
    from docsgpt.quotas.service import NoPayerError, QuotaExceededError

    pause_id = str(state.get("_pause_id") or "")
    agent_config = _agent_config(state)
    if agent_config is None:
        state["_ended"] = RESUME_FAILED
        if _release(pause_id):
            _end(state, RESUME_FAILED)
        return None
    caller = state.get("caller") or {}
    trigger = state.get("trigger")
    try:
        return run_agent_headless(
            agent_config,
            state.get("query") or "",
            tool_allowlist=caller.get("tool_allowlist") or [],
            model_id_override=state.get("model_id"),
            endpoint=_ENDPOINTS.get(str(trigger), "tool_resume"),
            conversation_id=state.get("conversation_id"),
            external_caller=bool(caller.get("external_caller")),
            public_link_caller=bool(caller.get("public_link_caller")),
            request_id=state.get("schedule_run_id") or state.get("webhook_task_id"),
            trace_user_id=state.get("trace_user_id"),
            payer=state.get("payer"),
            run_kind=state.get("run_kind") or ("published" if trigger in ("webhook", "api") else None),
            team_id=state.get("team_id"),
            tool_resume=tool_resume_of(state),
        )
    except NoPayerError:
        reason, sentence = "payer_left", None
    except QuotaExceededError as exc:
        if isinstance(exc, AgentLimitExceededError):
            from docsgpt.person_requests.resume import agent_limit_sentence

            reason, sentence = RESUME_FAILED, agent_limit_sentence(exc.exceeded)
        else:
            reason, sentence = "payer_out_of_allowance", None
    state["_ended"] = reason
    if _release(pause_id):
        _end(state, reason, sentence=sentence)
    return None


def _end(state: dict, reason: str, *, sentence: Optional[str] = None) -> None:
    """Tell the run's trigger that the rest did not go on; never raises.

    Args:
        state: The pause's state.
        reason: Why (``payer_left``, ``payer_out_of_allowance``, ``resume_failed``, ``timeout``).
        sentence: Why, in place of the reason's own sentence: a ``resume_failed`` that knows its cause.
    """
    try:
        if state.get("trigger") == "schedule" and state.get("schedule_run_id"):
            from docsgpt.api.user.scheduler_worker import finish_resumed_scheduled_run

            finish_resumed_scheduled_run(
                state["schedule_run_id"],
                {"answer": "", "tool_calls": [], "sources": [], "thought": ""},
                # A payer's stop is a pause reason and never counts toward auto-pause; the rest do.
                error_type=reason if reason in ("payer_left", "payer_out_of_allowance", TIMED_OUT) else "agent_error",
                error_text=sentence or _SENTENCE.get(reason, _SENTENCE[RESUME_FAILED]),
                timed_out=reason == TIMED_OUT,
            )
        else:
            logger.warning("the paused run of agent %s ended without going on: %s", state.get("agent_id"), reason)
    except Exception:
        logger.exception("Telling that the paused run of agent %s ended failed", state.get("agent_id"))


def _deliver(state: dict, outcome: dict) -> None:
    """Record the rest where the run's trigger keeps it; never raises."""
    try:
        trigger = state.get("trigger")
        if trigger == "schedule" and state.get("schedule_run_id"):
            from docsgpt.api.user.scheduler_worker import finish_resumed_scheduled_run

            finish_resumed_scheduled_run(state["schedule_run_id"], outcome)
        elif trigger == "api" and state.get("conversation_id"):
            _append_to_conversation(state, outcome)
    except Exception:
        logger.exception("Delivering the rest of the paused run of agent %s failed", state.get("agent_id"))


def _append_to_conversation(state: dict, outcome: dict) -> None:
    """The rest of a key's run, as a new message in the conversation it started (nobody is told)."""
    import uuid

    from docsgpt.storage.db.repositories.conversations import ConversationsRepository

    decided = state.get("decisions") or {}
    lines = []
    for call in state.get("pending_tool_calls") or []:
        verdict = (decided.get(str(call.get("call_id"))) or {}).get("decision") or "denied"
        lines.append(f"{call.get('action_name') or call.get('name')}: {verdict}")
    with db_session() as conn:
        ConversationsRepository(conn).append_message(
            str(state["conversation_id"]),
            {
                "id": str(uuid.uuid4()),
                "prompt": "Approval requests answered. " + "; ".join(lines),
                "response": outcome.get("answer") or "",
                "thought": outcome.get("thought") or "",
                "sources": outcome.get("sources") or [],
                "tool_calls": outcome.get("tool_calls") or [],
                "model_id": outcome.get("model_id"),
                "status": (
                    "failed" if outcome.get("error") and not (outcome.get("answer") or "").strip() else "complete"
                ),
                "metadata": {"continuation": True, "tool_requests": True},
            },
        )


def _release(pause_id: str) -> bool:
    """Delete the pause this resume claimed; False only when the sweep took it meanwhile (it ended the run).

    A failed delete counts as held: the run's end is still recorded, and the sweep deletes the row later.
    """
    try:
        with db_session() as conn:
            return AgentRunPausesRepository(conn).release(pause_id)
    except Exception:
        logger.exception("deleting pause %s failed (the sweep takes it)", pause_id)
        return True


def stop_for_deleted_agent(request_ids: list[str]) -> int:
    """End the runs a deleted agent left waiting on tool requests, and cancel those requests.

    Called once the agent's delete committed, with the ids read before it
    (the delete nulls ``agent_id``). Each pause is dropped and its request
    cancelled by the system (``resume.stop_waiting``), so it leaves Needs you
    and everyone asked hears ``request.cancelled``; nothing resumes. A
    scheduled run's row went with the agent's schedules, so there is no
    trigger to tell. A pause a resume already took ends on its own: the
    resume finds no agent. Best-effort: one failure is logged and the rest
    go on.

    Args:
        request_ids: The agent's open ``tool`` requests.

    Returns:
        How many were stopped.
    """
    from docsgpt.person_requests import resume

    stopped = 0
    for request_id in request_ids:
        try:
            stopped += bool(resume.stop_waiting(str(request_id), RESUME_FAILED, AGENT_DELETED))
        except Exception:
            logger.exception("ending the run behind request %s of a deleted agent failed", request_id)
    return stopped


def reap_pauses(*, now: Optional[datetime] = None) -> list[dict]:
    """Delete pauses nothing will carry on, ending a scheduled run's row as failed.

    A ``resuming`` pause untouched for :func:`stuck_resume_seconds` belongs
    to a resume whose worker died (at most once: it is not run again); a
    ``waiting`` pause no request about its current call points at, for
    :data:`ORPHAN_PAUSE_SECONDS`, is one whose request was never made.

    Args:
        now: The sweep's time (tests); now otherwise.

    Returns:
        The pauses deleted.
    """
    moment = now or datetime.now(timezone.utc)
    with db_session() as conn:
        gone = AgentRunPausesRepository(conn).reap(
            resuming_before=moment - timedelta(seconds=stuck_resume_seconds()),
            orphaned_before=moment - timedelta(seconds=ORPHAN_PAUSE_SECONDS),
        )
    for pause in gone:
        state = pause.get("state") or {}
        logger.warning("pause %s (%s) was left behind; its run ends here", pause.get("id"), pause.get("status"))
        if _paused_again(state):
            # The rest ran and stopped at a later call (a newer pause) before the worker died: it still waits.
            continue
        _end(state, RESUME_FAILED)
    return gone


def _paused_again(state: dict) -> bool:
    """Whether another pause carries the same scheduled run on (its rest stopped again at a later call)."""
    run_id = state.get("schedule_run_id")
    if not run_id:
        return False
    from sqlalchemy import text

    with db_readonly() as conn:
        row = conn.execute(
            text("SELECT 1 FROM agent_run_pauses WHERE state ->> 'schedule_run_id' = :run LIMIT 1"),
            {"run": str(run_id)},
        ).fetchone()
    return row is not None

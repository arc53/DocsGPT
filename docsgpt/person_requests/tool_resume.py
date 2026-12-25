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
   :data:`CANCELLED`), recorded as nobody's decision. The payer is checked as
   for a waiting workflow run (``resume.payer_stop``), and a scheduled run's
   budget (``resume.budget_stop``): a run that may not go on ends here,
   nobody asked again.
4. **Next call.** Another gated call of the same model turn still undecided:
   the pause goes back to ``waiting`` on it and a request asks about it
   (one request per call, in the order the model made them).
5. **Walk on.** Every call decided: ``run_agent_headless`` rebuilds the
   agent and carries the turn on through ``gen_continuation`` with the
   decisions (``tool_resume``), billing as the run started. A later gated
   call asks again (a new pause).
6. **Deliver.** The rest's outcome is saved on the pause first
   (``state.outcome``); so is the end of a run that does not go on (its
   payer, its budget, a failure: ``outcome.ended``). A scheduled run
   finishes its ``schedule_runs`` row (``finish_resumed_scheduled_run``:
   output before and after, tokens added, the failure count and events as
   for any run), and the pause is flagged ``recorded`` in that transaction.
   A team agent's key run gets the rest as a new message in its
   conversation. A webhook run's rest is its execution trace (source
   ``webhook``, the task id as request id): nothing calls the caller back.
   Then the pause is deleted. A delivery that fails leaves the pause with its
   outcome: the minute sweep delivers it again (:data:`DELIVERY_RETRY_SECONDS`
   apart, for up to :data:`DELIVERY_GIVE_UP_SECONDS`), never running the rest
   again; one already ``recorded`` only adds a one-time task's chat turn whose
   append failed.

Crash safety: the task is ``acks_late`` with no retries and the claim makes it
at most once. A worker that dies after the claim leaves the pause
``resuming``: a redelivered task loses the claim, and the minute sweep ends
the pause an hour later, or once the longest time limit a resume runs under has
passed (``reap_pauses``, ``stuck_resume_seconds``), delivering a scheduled run's
row as failed. An approved tool may or may not have run by then; its
``tool_call_attempts`` row says which. Nothing runs twice. A pause whose
run's end was recorded but whose delete failed is flagged ``done``: the sweep
only deletes it.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import Connection

from docsgpt.person_requests import tool_pause
from docsgpt.person_requests.resume import (
    AGENT_MOVED_BEFORE_ASKING,
    BUDGET_EXCEEDED,
    END_SENTENCES,
    PAYER_LEFT,
    PAYER_OUT_OF_ALLOWANCE,
    REQUEST_CANCELLED,
    REQUEST_DENIED,
    REQUEST_EXPIRED,
    RESUME_FAILED,
    TIMED_OUT,
    agent_limit_sentence,
    budget_stop,
    payer_stop,
)
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.agent_run_pauses import AgentRunPausesRepository
from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.tracing.schedule import saved_for_retry, scheduled_run

logger = logging.getLogger(__name__)

#: What the model reads for a call nobody approved in time, and for one whose request was cancelled.
NOT_ANSWERED = "Not run: nobody approved this action in time."
CANCELLED = "Not run: the request to approve this action was cancelled."
#: ... and for one nobody could be asked about.
NOBODY_ASKED = "Not run: nobody could be asked to approve this action."

#: How a tool request that stopped a call ended, by its decision's status: a person's deny (``answered``), no
#: answer in time, a cancel. A call nobody could be asked about (``unasked``) was stopped by no request.
_REQUEST_ENDINGS = {"answered": REQUEST_DENIED, "expired": REQUEST_EXPIRED, "cancelled": REQUEST_CANCELLED}
#: Which ending names a run several requests stopped: an expiry counts toward auto-pause, so it comes first.
_ENDING_ORDER = (REQUEST_EXPIRED, REQUEST_DENIED, REQUEST_CANCELLED)
#: Why a scheduled run that said nothing after a request stopped one of its calls could not finish.
REQUEST_ENDING_SENTENCES = {
    REQUEST_EXPIRED: "Nobody approved a tool call in time, so the run could not finish.",
    REQUEST_DENIED: "A person denied a tool call, so the run could not finish.",
    REQUEST_CANCELLED: "The request to approve a tool call was cancelled, so the run could not finish.",
}

#: The endpoint the rest of a run records, by trigger.
_ENDPOINTS = {"schedule": "schedule", "webhook": "webhook", "api": "tool_resume"}

#: The run's schedule was deleted while it waited (``resume.payer_stop``): it ends as a cancel does.
SCHEDULE_GONE = REQUEST_CANCELLED
#: Why the rest of a run did not go on (the scheduled run's ``error_type``), and its sentence: a workflow run's,
#: but a cancel here is the schedule's.
_SENTENCE = {
    **END_SENTENCES,
    SCHEDULE_GONE: "The schedule was deleted while this run waited, so the run stopped after the answer.",
}

#: The endings a scheduled run's row records under their own name; the rest are ``agent_error``.
_NAMED_ENDINGS = (PAYER_LEFT, PAYER_OUT_OF_ALLOWANCE, TIMED_OUT, REQUEST_CANCELLED, BUDGET_EXCEEDED)

#: A pause a resume claimed and never finished, and one whose request was never made, are deleted after these.
#: The first is a floor: a resume may run as long as its trigger's time limit (:func:`stuck_resume_seconds`).
STUCK_RESUME_SECONDS = 3600
ORPHAN_PAUSE_SECONDS = 3600
#: How long past the longest hard time limit a run or resume is left before a sweep counts it as stuck.
STUCK_RESUME_MARGIN_SECONDS = 600
#: How long an outcome a delivery failed to record waits before the sweep tries again, and when it gives up.
DELIVERY_RETRY_SECONDS = 600
DELIVERY_GIVE_UP_SECONDS = 86400
#: The triggers a resume's time limit is chosen by (``tasks.resume_time_limits``).
_TRIGGERS = ("app", "schedule", "webhook", "api")


def longest_run_seconds() -> int:
    """The longest hard time limit a run is held to, plus :data:`STUCK_RESUME_MARGIN_SECONDS`.

    A run, first or resumed, runs under its trigger's time limit
    (``tasks.resume_time_limits``), which the settings can raise past an hour.
    A sweep that takes a run (or a resume's pause) for dead waits at least this
    long, so it never ends one that is still running.

    Returns:
        Seconds.
    """
    from docsgpt.api.user.tasks import resume_time_limits

    longest = max(resume_time_limits(trigger)["time_limit"] for trigger in _TRIGGERS)
    return longest + STUCK_RESUME_MARGIN_SECONDS


def stuck_resume_seconds() -> int:
    """How long a ``resuming`` pause is left untouched before its resume counts as dead.

    A pause is only taken for dead once the longest run time limit has passed
    with a margin (:func:`longest_run_seconds`); never sooner than
    :data:`STUCK_RESUME_SECONDS`.

    Returns:
        Seconds.
    """
    return max(STUCK_RESUME_SECONDS, longest_run_seconds())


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
        _stop(str(claimed["id"]), claimed.get("state") or {}, TIMED_OUT)
        return {"resumed": False, "ended": TIMED_OUT}
    except Exception:
        logger.exception("Resuming the paused run of request %s failed", request_id)
        _stop(str(claimed["id"]), claimed.get("state") or {}, RESUME_FAILED)
        return {"resumed": False, "ended": RESUME_FAILED}


def _go_on(claimed: dict, request: dict) -> dict:
    """Record the decision, then end a run that may not go on, ask about the turn's next gated call or carry the run on.

    A run whose payer can no longer pay, or whose schedule's budget is
    already spent, ends before anyone is asked about its next call. The next
    call is asked about in the place its settled request kept
    (``count_open_tool_for_agent``): under the agent's lock, the pause is put
    back on it and the new request made in one transaction, counted against
    the cap like any run's. When it cannot be made (the cap is full anyway,
    or nobody can be asked), the turn's remaining calls are denied and the
    run goes on.
    """
    pause_id = str(claimed["id"])
    state = dict(claimed.get("state") or {})
    decisions = dict(state.get("decisions") or {})
    decisions[str((request.get("details") or {}).get("call_id"))] = decision_of(request)
    state["decisions"] = decisions
    stopped = _stopped(state)
    if stopped is not None:
        reason, sentence = stopped
        _stop(pause_id, state, reason, sentence=sentence)
        return {"resumed": False, "ended": reason}
    rest = tool_pause.undecided(state)
    if rest:
        from docsgpt.agents.unattended_approvals import OPEN_TOOL_REQUESTS_CAP, TOO_MANY_WAITING
        from docsgpt.person_requests.service import RequestOwnerMoved, ToolRequestsFull

        following = str(rest[0]["call_id"])
        try:
            asked = tool_pause.ask_about_call(
                state, pause_id, rest[0], cap=OPEN_TOOL_REQUESTS_CAP, under_lock=_rearm(pause_id, following, state)
            )
        except _PauseTaken:
            return _skipped("already_resumed")
        except RequestOwnerMoved:
            # The agent moved since the answer: the run ends as a move ends a waiting run, nobody asked.
            with db_session() as conn:
                pauses = AgentRunPausesRepository(conn)
                pauses.rearm(pause_id, current_call_id=following, state=state)
                reclaimed = pauses.claim(pause_id, following)
            if reclaimed is None:
                return _skipped("already_resumed")
            _stop(pause_id, state, REQUEST_CANCELLED, sentence=AGENT_MOVED_BEFORE_ASKING)
            return {"resumed": False, "ended": REQUEST_CANCELLED}
        except Exception as exc:
            if isinstance(exc, ToolRequestsFull):
                logger.info("agent %s has too many tool requests waiting; the rest of pause %s is denied",
                            state.get("agent_id"), pause_id)
                denial = TOO_MANY_WAITING
            else:
                logger.exception("asking about the next call of pause %s failed; its calls are denied", pause_id)
                denial = NOBODY_ASKED
            # Nothing was made, and the pause still points at its settled request: put back and taken
            # again, it lets go of the place that request kept, as the rest of the run needs none.
            with db_session() as conn:
                pauses = AgentRunPausesRepository(conn)
                pauses.rearm(pause_id, current_call_id=following, state=state)
                reclaimed = pauses.claim(pause_id, following)
            if reclaimed is None:
                return _skipped("already_resumed")
            for call in rest:
                decisions[str(call["call_id"])] = {"decision": "denied", "status": "unasked", "denial": denial}
        else:
            tool_pause.link(pause_id, str(asked["id"]), following)
            return {"resumed": False, "waiting": str(asked["id"])}
    with scheduled_run(state.get("schedule_run_id")):
        return _carry_on(pause_id, state)


class _PauseTaken(Exception):
    """The pause is no longer this resume's (the sweep took it), so the next call is not asked about."""


def _rearm(pause_id: str, call_id: str, state: dict) -> Callable[[Connection], None]:
    """The step that puts a claimed pause back to waiting on ``call_id``, run where its next request is made.

    In that transaction, under the agent's lock, the pause stops pointing at
    its settled request, which frees the place that request kept, and the
    new request takes it.

    Args:
        pause_id: The claimed pause.
        call_id: The call asked about next.
        state: The pause's state, with the decisions so far.

    Returns:
        The step, for ``create_request(under_lock=...)``; it raises ``_PauseTaken`` when the pause is gone.
    """

    def step(conn: Connection) -> None:
        if not AgentRunPausesRepository(conn).rearm(pause_id, current_call_id=call_id, state=state):
            raise _PauseTaken(pause_id)

    return step


def _stopped(state: dict) -> Optional[tuple[str, Optional[str]]]:
    """Why the run may not go on, and the sentence that says so: its payer, or its schedule's spent budget.

    Returns:
        ``(reason, sentence)`` (the sentence None for the reason's own), or None when it may go on.
    """
    stop = payer_stop(state, owner_id=state.get("owner_id"))
    if stop is not None:
        return stop, None
    spent = budget_stop(state)
    if spent is not None:
        return BUDGET_EXCEEDED, spent
    return None


def _carry_on(pause_id: str, state: dict) -> dict:
    """Run the rest of the turn with every decision, deliver it."""
    outcome = _run(state, pause_id)
    if outcome is None:
        return {"resumed": False, "ended": state.get("_ended") or RESUME_FAILED}
    if not _keep_outcome(pause_id, state, outcome):
        # The sweep took the pause while the rest was still going, and ended the run then: not recorded twice.
        logger.warning("pause %s was reaped while its resume ran; the rest is not recorded again", pause_id)
    elif _deliver(pause_id, state, outcome):
        _release(pause_id)
    # Otherwise the outcome stays on the pause, and the sweep delivers it again (``_deliver_again``).
    result: Dict[str, Any] = {"resumed": True, "status": _status(outcome)}
    if isinstance(outcome.get("waiting"), dict):
        result["waiting"] = outcome["waiting"].get("id")
    return result


def _keep_outcome(pause_id: str, state: dict, outcome: dict) -> bool:
    """Save the rest's outcome, or the run's end, on the pause before it is delivered, for a failed delivery to retry.

    Args:
        pause_id: The pause this resume claimed.
        state: Its state (without the outcome).
        outcome: ``run_agent_headless``'s outcome, or :func:`_ended`'s.

    Returns:
        False only when the sweep took the pause meanwhile (it ended the run). A failed write counts as held:
        the outcome is still delivered, just not kept for another try.
    """
    from docsgpt.storage.db.serialization import coerce_pg_native

    kept = {**state, "outcome": coerce_pg_native(outcome), "outcome_at": datetime.now(timezone.utc).isoformat()}
    try:
        with db_session() as conn:
            saved = AgentRunPausesRepository(conn).keep_outcome(pause_id, kept)
    except Exception:
        logger.exception("saving the outcome of pause %s failed; it is delivered once, without a retry", pause_id)
        return True
    if saved and state.get("schedule_run_id"):
        saved_for_retry(state["schedule_run_id"])
    return saved


def _status(outcome: dict) -> str:
    if isinstance(outcome.get("waiting"), dict):
        return "waiting"
    return "failed" if outcome.get("error") else "completed"


def tool_resume_of(state: dict, pause_id: Optional[str] = None) -> Dict[str, Any]:
    """What ``run_agent_headless`` carries the turn on with: the decisions as actions, who made each, the denials.

    Args:
        state: The pause's saved state, with every decision.
        pause_id: The pause, which the rest's tool calls are journaled under (it has no message to key them by).

    Returns:
        ``{state, pause_id, actions, deciders, denials}``.
    """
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
    return {"state": state, "pause_id": pause_id, "actions": actions, "deciders": deciders, "denials": denials}


def request_endings(state: dict) -> list[str]:
    """How the tool requests that stopped a call of a paused run ended: its earlier pauses' and this one's.

    A scheduled run that then says it can't finish ends as the first of
    them (:data:`_ENDING_ORDER`) rather than as its agent's failure.

    Args:
        state: The pause's state: ``request_endings`` (carried on from the run's earlier pauses) and
            ``decisions``.

    Returns:
        The distinct endings (``request_expired``, ``request_denied``, ``request_cancelled``), first the one
        that names the run.
    """
    found = {ending for ending in state.get("request_endings") or [] if ending in _ENDING_ORDER}
    for decided in (state.get("decisions") or {}).values():
        if isinstance(decided, dict) and decided.get("decision") != "approved":
            ending = _REQUEST_ENDINGS.get(str(decided.get("status")))
            if ending is not None:
                found.add(ending)
    return [ending for ending in _ENDING_ORDER if ending in found]


def _agent_config(state: dict) -> Optional[dict]:
    """The agent the rest runs as, while it exists."""
    from docsgpt.storage.db.repositories.agents import AgentsRepository

    agent_id = str(state.get("agent_id") or "")
    if not looks_like_uuid(agent_id):
        return None
    with db_readonly() as conn:
        agent = AgentsRepository(conn).get_by_id(agent_id)
    return dict(agent) if agent is not None else None


def _run(state: dict, pause_id: str) -> Optional[dict]:
    """The rest of the run through ``run_agent_headless``; None when it could not run (the run then ended)."""
    from docsgpt.agents.headless_runner import run_agent_headless
    from docsgpt.quotas.agent_limits import AgentLimitExceededError
    from docsgpt.quotas.service import NoPayerError, QuotaExceededError

    agent_config = _agent_config(state)
    if agent_config is None:
        state["_ended"] = RESUME_FAILED
        _stop(pause_id, state, RESUME_FAILED)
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
            tool_resume=tool_resume_of(state, pause_id),
            run_scope_id=state.get("run_scope_id"),
        )
    except NoPayerError:
        reason, sentence = PAYER_LEFT, None
    except QuotaExceededError as exc:
        if isinstance(exc, AgentLimitExceededError):
            reason, sentence = RESUME_FAILED, agent_limit_sentence(exc.exceeded)
        else:
            reason, sentence = PAYER_OUT_OF_ALLOWANCE, None
    state["_ended"] = reason
    _stop(pause_id, state, reason, sentence=sentence)
    return None


def _ended(reason: str, sentence: Optional[str] = None) -> dict:
    """The outcome of a run that did not go on: nothing said, and why (``ended``), delivered like a rest's."""
    return {
        "answer": "", "tool_calls": [], "sources": [], "thought": "", "ended": {"reason": reason, "sentence": sentence}
    }


def _stop(pause_id: str, state: dict, reason: str, *, sentence: Optional[str] = None) -> None:
    """End the claimed pause's run without going on: its end is kept on the pause, delivered, then the pause goes.

    Kept first, so an end whose delivery fails stays for the sweep to deliver
    again (``_deliver_again``); a pause the sweep took meanwhile is left
    alone, as the sweep ended its run.

    Args:
        pause_id: The pause this resume claimed.
        state: Its state.
        reason: Why (``payer_left``, ``payer_out_of_allowance``, ``resume_failed``, ``timeout``,
            ``request_cancelled``, ``budget_exceeded``).
        sentence: Why, in place of the reason's own sentence: a ``resume_failed`` that knows its cause, or the
            cancel's own sentence.
    """
    ended = _ended(reason, sentence)
    if _keep_outcome(pause_id, state, ended) and _deliver(pause_id, state, ended):
        _release(pause_id)


def _end(state: dict, reason: str, *, sentence: Optional[str] = None) -> None:
    """Tell the trigger of a run whose pause is already gone that it did not go on; never raises.

    Args:
        state: The pause's saved state.
        reason: Why, as for :func:`_stop`.
        sentence: Why, in place of the reason's own sentence.
    """
    try:
        _record(state, _ended(reason, sentence))
    except Exception:
        logger.exception("Telling that the paused run of agent %s ended failed", state.get("agent_id"))


def _record(state: dict, outcome: dict, *, on_record: Optional[Callable[[Connection, bool], None]] = None) -> bool:
    """Write the rest, or the run's end, where the run's trigger keeps it; raises when the write fails.

    Args:
        state: The pause's saved state.
        outcome: The rest's outcome, or :func:`_ended`'s.
        on_record: Run in the transaction that records the run's outcome.

    Returns:
        False when a one-time task's chat turn is still due (its append failed); True otherwise.
    """
    ended = outcome.get("ended")
    if state.get("trigger") == "schedule" and state.get("schedule_run_id"):
        from docsgpt.api.user.scheduler_worker import finish_resumed_scheduled_run

        how: Dict[str, Any] = {}
        if isinstance(ended, dict):
            reason = str(ended.get("reason") or RESUME_FAILED)
            how = {
                # A payer's stop is a pause reason and never counts toward auto-pause; the rest do. A cancel
                # (the agent deleted or moved while the run waited) names itself, as a workflow run's does.
                "error_type": reason if reason in _NAMED_ENDINGS else "agent_error",
                "error_text": ended.get("sentence") or _SENTENCE.get(reason, _SENTENCE[RESUME_FAILED]),
                "timed_out": reason == TIMED_OUT,
            }
        rest = {key: value for key, value in outcome.items() if key != "ended"}
        result = finish_resumed_scheduled_run(state["schedule_run_id"], rest, on_record=on_record, **how)
        return not (isinstance(result, dict) and result.get("chat_pending"))
    if ended:
        logger.warning(
            "the paused run of agent %s ended without going on: %s", state.get("agent_id"), ended.get("reason")
        )
    elif state.get("trigger") == "api" and state.get("conversation_id"):
        _append_to_conversation(state, outcome, on_record=on_record)
    return True


def _deliver(pause_id: str, state: dict, outcome: dict) -> bool:
    """Record the rest (or the run's end) where the run's trigger keeps it, once; never raises.

    A scheduled run's row or an API conversation's continuation message
    commits together with the pause's ``recorded`` flag.

    A pause already ``recorded`` (an earlier try wrote the outcome, then
    failed after) adds nothing again: only a one-time task's chat turn
    whose append failed is appended.

    Args:
        pause_id: The pause the outcome is kept on.
        state: Its state (without the outcome).
        outcome: The rest's outcome, or :func:`_ended`'s.

    Returns:
        True when it was recorded (or the trigger keeps nothing); False when a write failed.
    """
    try:
        recorded = state.get("recorded")
        if isinstance(recorded, dict):
            if recorded.get("chat") and state.get("schedule_run_id"):
                from docsgpt.api.user.scheduler_worker import append_resumed_turn

                return append_resumed_turn(str(state["schedule_run_id"]), outcome)
            return True
        return _record(state, outcome, on_record=_recorded(pause_id))
    except Exception:
        logger.exception("Delivering the rest of the paused run of agent %s failed", state.get("agent_id"))
        return False


def _recorded(pause_id: str) -> Callable[[Connection, bool], None]:
    """The step that flags the pause ``recorded`` where its outcome is written.

    Raises ``_PauseTaken`` when the pause is gone or already flagged
    (delivered meanwhile), so the outcome is not recorded twice.
    """

    def step(conn: Connection, chat: bool) -> None:
        if not AgentRunPausesRepository(conn).mark_recorded(pause_id, chat=chat):
            raise _PauseTaken(pause_id)

    return step


def _append_to_conversation(
    state: dict,
    outcome: dict,
    *,
    on_record: Optional[Callable[[Connection, bool], None]] = None,
) -> None:
    """The rest of a key's run, as a new message in the conversation it started (nobody is told)."""
    import uuid

    from docsgpt.storage.db.repositories.conversations import ConversationsRepository

    decided = state.get("decisions") or {}
    lines = []
    for call in state.get("pending_tool_calls") or []:
        verdict = (decided.get(str(call.get("call_id"))) or {}).get("decision") or "denied"
        lines.append(f"{call.get('action_name') or call.get('name')}: {verdict}")
    with db_session() as conn:
        if on_record is not None:
            on_record(conn, False)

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

    A failed delete counts as held: the run's end is still recorded (or was, by the delivery), and the pause
    is flagged ``done`` so the sweep deletes it later without recording that end again.
    """
    try:
        with db_session() as conn:
            return AgentRunPausesRepository(conn).release(pause_id)
    except Exception:
        logger.exception("deleting pause %s failed (the sweep takes it)", pause_id)
    try:
        with db_session() as conn:
            AgentRunPausesRepository(conn).mark_done(pause_id)
    except Exception:
        logger.exception("flagging pause %s done failed; the sweep may end its run again", pause_id)
    return True


def reap_pauses(*, now: Optional[datetime] = None) -> list[dict]:
    """End the pauses nothing will carry on, ending a scheduled run's row as failed.

    A ``resuming`` pause untouched for :func:`stuck_resume_seconds` belongs
    to a resume whose worker died (at most once: it is not run again); a
    ``waiting`` pause no request about its current call points at, for
    :data:`ORPHAN_PAUSE_SECONDS`, is one whose request was never made. Each
    keeps its run's end as its outcome until that is delivered, then goes; an
    end whose delivery fails is delivered again by a later sweep.

    Args:
        now: The sweep's time (tests); now otherwise.

    Returns:
        The pauses taken.
    """
    moment = now or datetime.now(timezone.utc)
    delivered = _deliver_again(moment)
    with db_session() as conn:
        taken = AgentRunPausesRepository(conn).reap(
            resuming_before=moment - timedelta(seconds=stuck_resume_seconds()),
            orphaned_before=moment - timedelta(seconds=ORPHAN_PAUSE_SECONDS),
            ended={"outcome": _ended(RESUME_FAILED), "outcome_at": moment.isoformat()},
        )
    for pause in taken:
        state = dict(pause.get("state") or {})
        if state.get("done"):
            # Its run's end was recorded; only its delete had failed. It is deleted now.
            continue
        pause_id = str(pause["id"])
        logger.warning("pause %s (%s) was left behind; its run ends here", pause_id, pause.get("status"))
        outcome = state.pop("outcome", None) or {}
        if _paused_again(state):
            # The rest ran and stopped at a later call (a newer pause) before the worker died: it still waits.
            _release(pause_id)
        elif _deliver(pause_id, state, outcome):
            _release(pause_id)
    return delivered + taken


def _deliver_again(moment: datetime) -> list[dict]:
    """Deliver the outcomes a resume saved but could not record, then delete their pauses.

    An outcome untouched for :data:`DELIVERY_RETRY_SECONDS` is tried again;
    one saved more than :data:`DELIVERY_GIVE_UP_SECONDS` ago is dropped with
    an error logged. The rest never runs again here.

    Args:
        moment: The sweep's time.

    Returns:
        The pauses delivered (or dropped) and deleted.
    """
    with db_session() as conn:
        due = AgentRunPausesRepository(conn).undelivered(before=moment - timedelta(seconds=DELIVERY_RETRY_SECONDS))
    done: list[dict] = []
    for pause in due:
        pause_id, state = str(pause["id"]), dict(pause.get("state") or {})
        outcome = state.pop("outcome", None) or {}
        saved_at = state.get("outcome_at")
        try:
            saved = datetime.fromisoformat(str(saved_at)) if saved_at else moment
        except ValueError:
            saved = moment
        if _deliver(pause_id, state, outcome):
            _release(pause_id)
            done.append(pause)
        elif moment - saved > timedelta(seconds=DELIVERY_GIVE_UP_SECONDS):
            logger.error("the rest of pause %s could not be delivered for a day; it is dropped", pause_id)
            _release(pause_id)
            done.append(pause)
    return done


def _paused_again(state: dict) -> bool:
    """Whether another pause carries the same scheduled run on (its rest stopped again at a later call)."""
    run_id = state.get("schedule_run_id")
    if not run_id:
        return False
    from sqlalchemy import text

    with db_readonly() as conn:
        row = conn.execute(
            text(
                "SELECT 1 FROM agent_run_pauses WHERE state ->> 'schedule_run_id' = :run "
                "AND (state ->> 'outcome') IS NULL AND (state ->> 'done') IS NULL LIMIT 1"
            ),
            {"run": str(run_id)},
        ).fetchone()
    return row is not None

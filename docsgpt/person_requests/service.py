"""A request's life: making it, answering it, cancelling it and the sweep that expires it.

Every change of a request is one short transaction that settles the row and
writes its audit event. Only once it has committed are people told (the
``request.*`` events and a few notifications, ``notices``) and the run that
waits on it enqueued to go on (:func:`_resume`), so nobody hears of, and no
run resumes on, an answer that rolled back.

The answer side returns an :class:`Outcome`: the request as the caller now
sees it (``serialize_request``) and, when nothing changed, a stable error
code (``NOT_FOUND`` … ``CANCELLED``) the routes turn into a status.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from sqlalchemy import Connection, text

from docsgpt.agents.workflows.schemas import wait_seconds
from docsgpt.api.audit import record_event
from docsgpt.core.settings import settings
from docsgpt.person_requests.asked import lock_answer_rights, may_answer, may_view, resolve_asked
from docsgpt.person_requests.notices import (
    REQUEST_ANSWERED,
    REQUEST_CANCELLED,
    REQUEST_CREATED,
    REQUEST_EXPIRED,
    announce_answered,
    announce_cancelled,
    announce_created,
    announce_expired,
    event_payload,
    source_ref,
)
from docsgpt.person_requests.serialize import serialize_request
from docsgpt.person_requests.state import COMMENT_MAX_CHARS, clean_field_values, deadline_passed
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.auth_events import SYSTEM_ACTOR_API_KEY
from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.workspaces.locks import lock_owner_items
from docsgpt.workspaces.principal import is_principal_id, team_of_principal

logger = logging.getLogger(__name__)

#: Error codes of the answer side, stable for the API.
NOT_FOUND = "not_found"
NOT_ALLOWED = "not_allowed"
NOT_STARTER = "not_starter"
BAD_REQUEST = "bad_request"
BAD_ANSWER = "bad_answer"
BAD_FIELD_VALUES = "bad_field_values"
COMMENT_TOO_LONG = "comment_too_long"
ALREADY_ANSWERED = "already_answered"
EXPIRED = "expired"
CANCELLED = "cancelled"

#: What each error code says.
ERROR_MESSAGES = {
    NOT_FOUND: "Request not found.",
    NOT_ALLOWED: "You are not among the people who may answer this request.",
    NOT_STARTER: "Only the person who started the run can cancel this request.",
    BAD_REQUEST: "The request body is not valid.",
    BAD_ANSWER: "Pick one of the request's answers.",
    BAD_FIELD_VALUES: "Some of the details are not valid.",
    COMMENT_TOO_LONG: f"The comment is longer than {COMMENT_MAX_CHARS} characters.",
    ALREADY_ANSWERED: "Someone answered this request first.",
    EXPIRED: "This request expired before it was answered.",
    CANCELLED: "This request was cancelled.",
}

#: The error a request that is no longer open answers with, by its status.
_CLOSED_ERRORS = {"answered": ALREADY_ANSWERED, "expired": EXPIRED, "cancelled": CANCELLED}

#: Who the audit names when no person acted: the expiry sweep, and a run nobody started in the app.
SYSTEM_ACTOR_EXPIRY = "system:expiry"
SYSTEM_ACTOR_WEBHOOK = "system:webhook"
SYSTEM_ACTOR = "system"

#: Requests one expiry sweep settles at most; the next sweep takes the rest.
EXPIRE_BATCH = 100

#: How long after a request was settled a run still waiting on it counts as missed by its resume: the enqueue
#: that follows the commit had time to land. There is no upper age: a broker outage of any length is caught up.
RECONCILE_GRACE_SECONDS = 120
#: Missed resumes one sweep enqueues at most.
RECONCILE_BATCH = 50

#: Closed requests one sweep deletes at most past ``PERSON_REQUESTS_RETENTION_DAYS``; the next sweep takes the rest.
PURGE_BATCH = 500


class ToolRequestsFull(Exception):
    """The agent already has as many ``tool`` requests open as ``open_tool_cap`` allows; nothing was made."""


class RequestOwnerMoved(Exception):
    """The run's agent or workflow moved to another workspace after the run started; nothing was made.

    The run would ask its old workspace's people, paid as it was: it ends instead, as a run left waiting by
    the move does (``resume.AGENT_MOVED``).
    """


def _owner_moved(
    conn: Connection, owner_id: str, *, agent_id: Optional[str], workflow_run_id: Optional[str]
) -> bool:
    """Whether the agent, or the run's workflow, is no longer owned by ``owner_id``.

    A row that is gone counts as unmoved: a delete stops the runs it leaves itself.

    Args:
        conn: Open connection holding ``owner_id``'s items lock.
        owner_id: The owner the run started under.
        agent_id: The run's agent, if any.
        workflow_run_id: The waiting workflow run, for a ``step`` request.

    Returns:
        True when either now has another owner.
    """
    owners = []
    if agent_id and looks_like_uuid(str(agent_id)):
        owners.append(
            conn.execute(
                text("SELECT user_id FROM agents WHERE id = CAST(:id AS uuid)"), {"id": str(agent_id)}
            ).scalar()
        )
    if workflow_run_id and looks_like_uuid(str(workflow_run_id)):
        owners.append(
            conn.execute(
                text(
                    "SELECT w.user_id FROM workflow_runs r JOIN workflows w ON w.id = r.workflow_id "
                    "WHERE r.id = CAST(:id AS uuid)"
                ),
                {"id": str(workflow_run_id)},
            ).scalar()
        )
    return any(owner is not None and str(owner) != str(owner_id) for owner in owners)


def _answers(answers: Any) -> list[dict]:
    out = []
    for answer in answers or []:
        if hasattr(answer, "model_dump"):
            answer = answer.model_dump(by_alias=True)
        if isinstance(answer, dict) and answer.get("sourceHandle"):
            out.append({"label": str(answer.get("label") or ""), "sourceHandle": str(answer["sourceHandle"])})
    return out


def _fields(fields: Any) -> list[dict]:
    out = []
    for spec in fields or []:
        if hasattr(spec, "model_dump"):
            spec = spec.model_dump()
        if isinstance(spec, dict) and spec.get("key"):
            out.append(
                {
                    "key": str(spec["key"]),
                    "label": str(spec.get("label") or ""),
                    "type": spec.get("type") or "text",
                    "default": "" if spec.get("default") is None else str(spec.get("default")),
                    "options": [str(o) for o in spec.get("options") or [] if o is not None],
                }
            )
    return out


def create_request(
    *,
    kind: str,
    owner_id: str,
    title: str,
    message: str,
    answers: Any,
    ask: Any,
    wait: Optional[str],
    trigger: str,
    starter_id: Optional[str] = None,
    fields: Any = None,
    details: Optional[dict] = None,
    workflow_run_id: Optional[str] = None,
    node_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    agent_id: Optional[str] = None,
    now: Optional[datetime] = None,
    request_id: Optional[str] = None,
    open_tool_cap: Optional[int] = None,
    under_lock: Optional[Callable[[Connection], None]] = None,
) -> dict:
    """Make a request and tell the people it asks.

    Works out who is asked (``resolve_asked``) in the workspace of ``owner_id``
    (a team's principal: that team; a person: Personal), sets the deadline
    from ``wait``, inserts the row in its own short transaction, then, once
    committed, sends ``request.created`` to everyone asked and the starter and
    a notification to everyone asked (``notices.announce_created``). A failure
    to tell them is logged, never raised: the committed request is returned.

    The message and the fields' defaults arrive rendered: the caller renders
    them with the run's state.

    Args:
        kind: ``step`` (an Ask a Person step) or ``tool`` (a tool call waiting for approval).
        owner_id: The workflow's (or agent's) owner.
        title: The request's title (the step's title, or the tool action's).
        message: The rendered message.
        answers: ``[{label, sourceHandle}]`` (dicts or ``AskPersonAnswer``).
        ask: The node's ``ask`` (a dict or ``AskPersonAsk``).
        wait: ``1h``, ``1d``, ``3d``, ``7d`` or ``30d``; None is ``3d``.
        trigger: ``app``, ``schedule``, ``webhook`` or ``api``.
        starter_id: The person who started the run (a schedule's: who set it); None for outside access.
        fields: ``[{key, label, type, default, options}]`` (dicts or ``AskPersonField``), defaults rendered.
        details: What a tool request shows (``{tool, action, arguments, call_id, …}``); None for a step.
        workflow_run_id: The waiting run (required for a step).
        node_id: The step's node (required for a step).
        conversation_id: The chat the run was started from, if any.
        agent_id: The agent that ran it, if any.
        now: The creation time (tests); now otherwise.
        request_id: The request's id, decided beforehand (a waiting run's checkpoint names it); fresh otherwise.
        open_tool_cap: For a new run's ``tool`` request, the most of the agent's ``tool`` requests open at
            once. Counted under the agent's lock in the transaction that inserts, so concurrent runs can't
            overshoot it. None counts nothing.
        under_lock: Run in the insert's transaction, after the agent's lock is taken and before the count: a
            run already waiting puts its pause back there, freeing the place its settled request kept for this
            one. Its error, like the insert's, makes nothing.

    Returns:
        dict: The new ``person_requests`` row, as committed.

    Raises:
        ValueError: An unknown ``wait``, kind or trigger, or nobody to ask (a Personal owner that is not a
            person).
        ToolRequestsFull: ``open_tool_cap`` is reached.
        RequestOwnerMoved: The agent or the run's workflow moved to another workspace since the run started.
        sqlalchemy.exc.IntegrityError: The run already waits on an open request.
    """
    moment = now or datetime.now(timezone.utc)
    deadline = moment + timedelta(seconds=wait_seconds(wait))
    team_id = team_of_principal(owner_id)
    with db_session() as conn:
        # A move holds this lock until it commits, and reads the requests it stops after taking it: a request
        # made first is among them, and one made after sees the new owner and is not made.
        lock_owner_items(conn, owner_id)
        if _owner_moved(conn, owner_id, agent_id=agent_id, workflow_run_id=workflow_run_id):
            raise RequestOwnerMoved(str(agent_id or workflow_run_id))
        repo = PersonRequestsRepository(conn)
        if open_tool_cap is not None and agent_id:
            repo.lock_tool_requests_of(str(agent_id))
        if under_lock is not None:
            under_lock(conn)
        if open_tool_cap is not None and agent_id:
            if repo.count_open_tool_for_agent(str(agent_id), limit=open_tool_cap) >= open_tool_cap:
                raise ToolRequestsFull(str(agent_id))
        asked = resolve_asked(
            conn, ask, team_id=team_id, owner_id=owner_id, starter_id=starter_id, trigger=trigger
        )
        request = repo.create(
            kind=kind,
            team_id=team_id,
            owner_id=owner_id,
            title=title,
            message=message,
            answers=_answers(answers),
            fields=_fields(fields),
            details=details,
            ask=asked.ask,
            asked_user_ids=asked.user_ids,
            deadline=deadline,
            starter_id=starter_id,
            trigger=trigger,
            workflow_run_id=workflow_run_id,
            node_id=node_id,
            conversation_id=conversation_id,
            agent_id=agent_id,
            created_at=moment if now is not None else None,
            request_id=request_id,
        )
        payload = event_payload(conn, request)
        _audit(conn, REQUEST_CREATED, request, actor=_creator(request), source=payload["source"])
    try:
        announce_created(request, payload)
    except Exception:  # noqa: BLE001 - the request is committed: the caller must see it made, told or not
        logger.exception("announcing request %s failed; it stays open in Activity", request.get("id"))
    return request


@dataclass(frozen=True)
class Outcome:
    """What an answer or a cancel did.

    Attributes:
        error: None when the request was settled; else one of the error codes (``NOT_FOUND`` …).
        request: The request as the caller sees it now (``serialize_request``); None for ``NOT_FOUND``.
        field_errors: One message per refused field value (``BAD_FIELD_VALUES``).
    """

    error: Optional[str] = None
    request: Optional[dict] = None
    field_errors: list[str] = field(default_factory=list)

    @property
    def message(self) -> str:
        """The error's readable message, or an empty string."""
        return ERROR_MESSAGES.get(self.error or "", "")


def _creator(request: dict) -> str:
    """Who the audit names for a new request: its starter, else what started the run."""
    starter = request.get("starter_id")
    if starter and not is_principal_id(starter):
        return str(starter)
    trigger = request.get("trigger")
    if trigger == "webhook":
        return SYSTEM_ACTOR_WEBHOOK
    if trigger == "api":
        return SYSTEM_ACTOR_API_KEY
    return SYSTEM_ACTOR


def _audit(conn: Connection, event: str, request: dict, *, actor: str, source: Optional[dict] = None) -> None:
    """Write a request's audit event in the caller's transaction (best effort; never the message or comment).

    Args:
        conn: The transaction that changes the request.
        event: ``request.created``, ``request.answered``, ``request.expired`` or ``request.cancelled``.
        request: The row as it now stands.
        actor: Who did it: a person, or a ``system:…`` actor.
        source: Its ``source_ref``, when the caller has it; read here otherwise.
    """
    try:
        if source is None:
            with conn.begin_nested():
                source = source_ref(conn, request)
    except Exception:
        logger.warning("reading the source of request %s for the audit failed", request.get("id"), exc_info=True)
        source = None
    record_event(
        conn,
        event,
        actor=actor,
        request_id=str(request["id"]),
        kind=request.get("kind"),
        title=request.get("title"),
        team_id=str(request["team_id"]) if request.get("team_id") else None,
        source=source,
        workflow_run_id=request.get("workflow_run_id"),
        node_id=request.get("node_id"),
        conversation_id=request.get("conversation_id"),
        trigger=request.get("trigger"),
        starter_id=request.get("starter_id"),
        asked_user_ids=list(request.get("asked_user_ids") or []),
        answer=request.get("answer"),
        status=request.get("status"),
    )


def _resume(request: dict) -> None:
    """Carry on whatever waited on a settled request; call it after the commit. Never raises.

    The one dispatch point, keyed on the request's kind: a ``step`` request
    enqueues ``resume_workflow_run`` for its run; a ``tool`` request (a tool
    call waiting for approval with nobody in the chat) enqueues
    ``resume_tool_request``, which applies the decision to the paused run
    (``person_requests.tool_resume``). Either is held to the time limit of
    the trigger that started the run (``tasks.resume_time_limits``).

    Args:
        request: The settled row.
    """
    kind = request.get("kind")
    request_id = str(request["id"])
    try:
        from docsgpt.api.user.tasks import resume_time_limits

        limits = resume_time_limits(request.get("trigger"))
        if kind == "step":
            run_id = request.get("workflow_run_id")
            if not run_id:
                logger.warning("request %s settled with no run to resume", request_id)
                return
            from docsgpt.api.user.tasks import resume_workflow_run

            resume_workflow_run.apply_async(args=(str(run_id), request_id), **limits)
        elif kind == "tool":
            from docsgpt.api.user.tasks import resume_tool_request

            resume_tool_request.apply_async(args=(request_id,), **limits)
    except Exception:
        logger.exception("enqueuing the resume of request %s failed", request_id)


def _closed_error(request: dict, moment: datetime) -> Optional[str]:
    """The error a request that cannot be settled now answers with: closed, or past its deadline."""
    status = request.get("status")
    if status in _CLOSED_ERRORS:
        return _CLOSED_ERRORS[status]
    if deadline_passed(request, moment):
        return EXPIRED
    return None


def answer_request(
    request_id: str,
    user_id: str,
    *,
    answer: Any,
    comment: Any = None,
    field_values: Any = None,
    now: Optional[datetime] = None,
) -> Outcome:
    """Answer a request, if this is the first answer.

    Checks, in order: the person may read it (else ``NOT_FOUND``, so nobody
    learns it exists); it is still open and before its deadline (else
    ``ALREADY_ANSWERED`` / ``CANCELLED`` / ``EXPIRED``: an answer after the
    deadline is refused even before the sweep has expired it); they may still
    answer it (``may_answer``: asked, still in the team, still holding the
    role asked; else ``NOT_ALLOWED``, or ``NOT_FOUND`` when they may no longer
    read it either), checked while holding the rows it reads
    (``lock_answer_rights``) so a change in flight is never outrun; the answer is one of its handles
    (``BAD_ANSWER``); the filled-in values (``clean_field_values``,
    ``BAD_FIELD_VALUES``); the comment (``BAD_REQUEST`` when not text,
    ``COMMENT_TOO_LONG``). Then one atomic claim: when someone else answered
    a moment earlier this one loses with ``ALREADY_ANSWERED`` and the detail
    names who did.

    Once the answer commits (with its ``request.answered`` audit event),
    everyone asked and the starter get ``request.answered``, and a ``step``
    request's run is enqueued to go on.

    Args:
        request_id: The request.
        user_id: Who answers.
        answer: The chosen answer's handle (``answers[].sourceHandle``).
        comment: Their comment, or None.
        field_values: ``{field key: value}``, or None.
        now: The answer's time (tests); now otherwise.

    Returns:
        Outcome: The request as the person now sees it, and the error when nothing was recorded.
    """
    moment = now or datetime.now(timezone.utc)
    with db_session() as conn:
        repo = PersonRequestsRepository(conn)
        request = repo.get(request_id)
        if request is None or not may_view(conn, request, user_id):
            return Outcome(NOT_FOUND)

        def refuse(error: str, row: dict = request, **extra: Any) -> Outcome:
            return Outcome(error, serialize_request(conn, row, user_id, now=moment), **extra)

        closed = _closed_error(request, moment)
        if closed:
            return refuse(closed)
        # Checked under the rows it reads, so a demotion, removal or unshare in flight lands before or after.
        lock_answer_rights(conn, request, user_id)
        if not may_answer(conn, request, user_id):
            # A removal that landed before the lock hides the request, as it would have before the first read.
            if not may_view(conn, request, user_id):
                return Outcome(NOT_FOUND)
            return refuse(NOT_ALLOWED)
        handles = {a.get("sourceHandle") for a in request.get("answers") or [] if isinstance(a, dict)}
        if not isinstance(answer, str) or answer not in handles:
            return refuse(BAD_ANSWER)
        values, errors = clean_field_values(request.get("fields") or [], field_values)
        if errors:
            return refuse(BAD_FIELD_VALUES, field_errors=errors)
        if comment is not None and not isinstance(comment, str):
            return refuse(BAD_REQUEST)
        comment = (comment or "").strip() or None
        if comment and len(comment) > COMMENT_MAX_CHARS:
            return refuse(COMMENT_TOO_LONG)

        claim = repo.claim_answer(
            request_id, user_id, answer=answer, comment=comment, field_values=values or None, now=moment
        )
        if not claim.won:
            row = claim.request or request
            return refuse(_closed_error(row, moment) or NOT_ALLOWED, row)
        settled = claim.request
        payload = event_payload(conn, settled)
        _audit(conn, REQUEST_ANSWERED, settled, actor=user_id, source=payload["source"])
        detail = serialize_request(
            conn, settled, user_id, now=moment, workspace=payload["workspace"], source=payload["source"]
        )
    _resume(settled)
    announce_answered(settled, payload)
    return Outcome(None, detail)


def cancel_request(request_id: str, user_id: str, *, now: Optional[datetime] = None) -> Outcome:
    """Cancel a request: its starter only, only while it is open and before its deadline.

    Someone who may not read it gets ``NOT_FOUND``; someone asked who did not
    start it ``NOT_STARTER``; a request already settled, or past its deadline
    (the sweep expires it), the error of its state. Once the cancel commits
    (with its ``request.cancelled`` audit event), everyone asked and the
    starter get ``request.cancelled`` and a ``step`` request's run is
    enqueued: it ends as cancelled.

    Args:
        request_id: The request.
        user_id: Who cancels.
        now: The time (tests); now otherwise.

    Returns:
        Outcome: The request as the person now sees it, and the error when nothing changed.
    """
    moment = now or datetime.now(timezone.utc)
    with db_session() as conn:
        repo = PersonRequestsRepository(conn)
        request = repo.get(request_id)
        if request is None or not may_view(conn, request, user_id):
            return Outcome(NOT_FOUND)
        if request.get("starter_id") != user_id:
            return Outcome(NOT_STARTER, serialize_request(conn, request, user_id, now=moment))
        closed = _closed_error(request, moment)
        if closed:
            return Outcome(closed, serialize_request(conn, request, user_id, now=moment))
        settled = repo.cancel(request_id, user_id, now=moment)
        if settled is None:
            row = repo.get(request_id) or request
            return Outcome(_closed_error(row, moment) or NOT_STARTER, serialize_request(conn, row, user_id, now=moment))
        payload = event_payload(conn, settled)
        _audit(conn, REQUEST_CANCELLED, settled, actor=user_id, source=payload["source"])
        detail = serialize_request(
            conn, settled, user_id, now=moment, workspace=payload["workspace"], source=payload["source"]
        )
    _resume(settled)
    announce_cancelled(settled, payload)
    return Outcome(None, detail)


def cancel_by_system(request_id: str, *, now: Optional[datetime] = None) -> Optional[dict]:
    """Cancel an open request because what waits on it was ended another way; tell everyone asked.

    For a caller that has already ended the run (or dropped the pause) itself:
    the cancel commits with its ``request.cancelled`` audit event (actor
    ``system``), then everyone asked and the starter get ``request.cancelled``.
    Nothing is enqueued to resume.

    Args:
        request_id: The request.
        now: The time (tests); now otherwise.

    Returns:
        The cancelled row, or None when it was no longer open.
    """
    with db_session() as conn:
        settled = PersonRequestsRepository(conn).cancel(str(request_id), None, now=now)
        if settled is None:
            return None
        payload = event_payload(conn, settled)
        _audit(conn, REQUEST_CANCELLED, settled, actor=SYSTEM_ACTOR, source=payload["source"])
    announce_cancelled(settled, payload)
    return settled


def reenqueue_missed_resumes(*, now: Optional[datetime] = None, limit: int = RECONCILE_BATCH) -> list[dict]:
    """Enqueue again the resume of runs still waiting behind a request settled a while ago.

    The answer side enqueues a resume once the settle commits; when that
    enqueue fails (the broker was down) nothing else would, and the run would
    wait forever on a request nobody can answer any more. Every minute this
    takes the requests settled more than ``RECONCILE_GRACE_SECONDS`` ago whose
    run still waits on them, however long ago, and enqueues their resume again through the same dispatch point
    (:func:`_resume`). A resume that is already on its way is harmless to
    repeat: the run is claimed once (``claim_resume``), and the loser does
    nothing.

    Args:
        now: The sweep's time (tests); now otherwise.
        limit: Most resumes enqueued in one call.

    Returns:
        The settled requests whose resume was enqueued again.
    """
    moment = now or datetime.now(timezone.utc)
    with db_readonly() as conn:
        missed = PersonRequestsRepository(conn).settled_behind_waiting(
            before=moment - timedelta(seconds=RECONCILE_GRACE_SECONDS),
            limit=limit,
        )
    for request in missed:
        logger.warning("request %s was settled but its run still waits: enqueuing its resume again", request["id"])
        _resume(request)
    return missed


def expire_overdue_requests(*, now: Optional[datetime] = None, limit: int = EXPIRE_BATCH) -> list[dict]:
    """Expire the open requests past their deadline, then tell people and carry the runs on.

    The expiry and its ``request.expired`` audit events commit together;
    ``expire_overdue`` skips rows another sweep or an answer holds, so two
    sweeps racing never expire a request twice. After the commit each one is
    announced (``request.expired``) and a ``step`` request's run is enqueued
    to follow ``no_answer`` (or end as expired). At most ``limit`` per call.

    Args:
        now: The sweep's time (tests); now otherwise.
        limit: Most requests in one call; the next sweep takes the rest.

    Returns:
        The rows it expired.
    """
    payloads: dict[str, dict] = {}
    with db_session() as conn:
        expired = PersonRequestsRepository(conn).expire_overdue(now=now, limit=limit)
        for request in expired:
            # Read in the expiring transaction, as the other settles read theirs; a row whose names can't be
            # read is expired and audited all the same, only not announced.
            try:
                with conn.begin_nested():
                    payloads[str(request["id"])] = event_payload(conn, request)
            except Exception:
                logger.exception("reading the notice of expired request %s failed", request.get("id"))
            payload = payloads.get(str(request["id"]))
            source = payload["source"] if payload is not None else None
            _audit(conn, REQUEST_EXPIRED, request, actor=SYSTEM_ACTOR_EXPIRY, source=source)
    for request in expired:
        _resume(request)
    for request in expired:
        payload = payloads.get(str(request["id"]))
        if payload is not None:
            announce_expired(request, payload)
    return expired


def purge_closed_requests(*, now: Optional[datetime] = None, limit: int = PURGE_BATCH) -> int:
    """Delete the request rows closed more than ``PERSON_REQUESTS_RETENTION_DAYS`` ago.

    Only the ``person_requests`` rows go, with the answer, comment, field
    values and tool call arguments they hold. Copies made when a request
    settled follow their own retention: the answer in a workflow run's state,
    the comment in a resumed chat's continuation, a denial's comment in the
    resumed agent turn. Open requests are never deleted, nor a closed one a
    waiting run or paused agent run still needs (see
    :meth:`PersonRequestsRepository.purge_closed_before`). At most ``limit``
    per call, oldest first; the next sweep takes the rest.

    Args:
        now: The sweep's time (tests); now otherwise.
        limit: Most requests in one call.

    Returns:
        How many requests were deleted.
    """
    moment = now or datetime.now(timezone.utc)
    cutoff = moment - timedelta(days=int(settings.PERSON_REQUESTS_RETENTION_DAYS))
    with db_session() as conn:
        return PersonRequestsRepository(conn).purge_closed_before(cutoff, limit=limit)

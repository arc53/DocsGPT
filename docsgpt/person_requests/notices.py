"""Telling people about a request: the ``request.*`` events and the "Waiting for you" notification.

Events go to people, one by one, through ``publish_user_event``; never to a
team's principal. Every ``request.*`` event carries the same payload
(:func:`event_payload`), enough for a toast row, plus ``you_are_asked`` for
the one it is sent to. Only the people asked get a notification
(``notify_user``: nothing while they watch the chat, a toast in an open tab,
else a push); a starter who is not asked gets the event only.

Once a request is settled (``answered``, ``expired``, ``cancelled``) the
event goes to the same people, so everyone else asked drops it from their
toast and "Needs you". Beyond that event, only the starter may get a
notification, and only when the run has no chat and they did not settle it
themselves: an answer someone else gave (``request_answered``) or an expiry
(``request_expired``). A run started from a chat goes on as a new message in
that chat, with its own notification, so nothing is sent here for it. A
cancel is the starter's own act and tells nobody beyond the event.

A team request reaches only people still in the team when the event is sent
(:func:`current_recipients`, one query): the payload names the request, the
workspace, the source and who answered, which someone who has left may no
longer see. When the team cannot be read, nobody is told.
"""

from __future__ import annotations

import logging
from typing import Iterable, Optional

from sqlalchemy import Connection, text

from docsgpt.events.publisher import publish_user_event
from docsgpt.notifications.notify import notify_user
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.storage.db.repositories.users import UsersRepository
from docsgpt.storage.db.session import db_readonly
from docsgpt.workspaces.principal import is_principal_id

logger = logging.getLogger(__name__)

REQUEST_CREATED = "request.created"
REQUEST_ANSWERED = "request.answered"
REQUEST_EXPIRED = "request.expired"
REQUEST_CANCELLED = "request.cancelled"

#: The ``notify_user`` kind of a request (push heading "Waiting for you").
NOTIFY_KIND = "request"

#: The ``notify_user`` kinds of a settled request, sent to its starter only (see the module's docstring).
NOTIFY_KIND_ANSWERED = "request_answered"
NOTIFY_KIND_EXPIRED = "request_expired"

#: The notification body of an expiry.
EXPIRED_BODY = "No answer in time"

#: The name the Personal workspace goes by in a payload.
PERSONAL_NAME = "Personal"


def request_url(request: dict) -> str:
    """Where Review goes: Activity, with the request's panel open (the app switches workspace)."""
    return f"/activity?request={request['id']}"


def workspace_of(team_id: Optional[object], team_name: Optional[str]) -> dict:
    """``{id, name}`` of a workspace: the team, or ``{None, "Personal"}`` without one.

    Args:
        team_id: The team's id, or None for Personal.
        team_name: The team's name, read with it.

    Returns:
        The workspace.
    """
    if not team_id:
        return {"id": None, "name": PERSONAL_NAME}
    return {"id": str(team_id), "name": team_name or ""}


def workspace_ref(conn: Connection, request: dict) -> dict:
    """``{id, name}`` of the request's workspace (:func:`workspace_of`), reading the team's name."""
    team_id = request.get("team_id")
    if not team_id:
        return workspace_of(None, None)
    team = TeamsRepository(conn).get(str(team_id)) or {}
    return workspace_of(team_id, team.get("name"))


def request_source(row: dict) -> dict:
    """``{kind, name, agent_id, workflow_id}``: what a request comes from, given its agent's and workflow's names.

    ``kind`` is ``workflow`` for a step, ``agent`` for a tool call. The name is
    the agent's when there is one (a workflow runs as an agent), else the
    workflow's. Lists read the names with their rows; :func:`source_ref`
    reads them for one request.

    Args:
        row: A request row with ``kind``, ``agent_id``, ``agent_name``, ``workflow_id`` and ``workflow_name``.

    Returns:
        The source.
    """
    agent_id, workflow_id = row.get("agent_id"), row.get("workflow_id")
    return {
        "kind": "workflow" if row.get("kind") == "step" else "agent",
        "name": row.get("agent_name") or row.get("workflow_name") or "",
        "agent_id": str(agent_id) if agent_id else None,
        "workflow_id": str(workflow_id) if workflow_id else None,
    }


def source_ref(conn: Connection, request: dict) -> dict:
    """:func:`request_source` of one request, reading its agent's and workflow's names."""
    agent_id = request.get("agent_id")
    row = conn.execute(
        text(
            """
            SELECT (SELECT name FROM agents WHERE id = CAST(:agent AS uuid)) AS agent_name,
                   w.id AS workflow_id, w.name AS workflow_name
            FROM (SELECT 1) one
            LEFT JOIN workflow_runs r ON r.id = CAST(:run AS uuid)
            LEFT JOIN workflows w ON w.id = r.workflow_id
            """
        ),
        {"agent": str(agent_id) if agent_id else None, "run": request.get("workflow_run_id")},
    ).fetchone()
    agent_name, workflow_id, workflow_name = (row or (None, None, None))
    return request_source(
        {
            "kind": request.get("kind"),
            "agent_id": agent_id,
            "agent_name": agent_name,
            "workflow_id": workflow_id,
            "workflow_name": workflow_name,
        }
    )


def person_labels(conn: Connection, user_ids: Iterable[Optional[str]]) -> dict[str, str]:
    """``{user_id: label}``: each person's email when on file, else their id."""
    ids = [u for u in dict.fromkeys(user_ids) if u]
    emails = UsersRepository(conn).emails_for(ids) if ids else {}
    return {u: emails.get(u) or u for u in ids}


def person_ref(user_id: Optional[str], labels: dict[str, str]) -> Optional[dict]:
    """``{user_id, label}``, or None for nobody."""
    if not user_id:
        return None
    return {"user_id": user_id, "label": labels.get(user_id) or user_id}


def event_payload(conn: Connection, request: dict) -> dict:
    """The payload every ``request.*`` event carries.

    Args:
        conn: Open connection, to read the names.
        request: The ``person_requests`` row.

    Returns:
        ``{request_id, kind, title, status, deadline, created_at, closed_at, workspace {id, name},
        source {kind, name, agent_id, workflow_id}, starter {user_id, label} | None, trigger,
        answered_by {user_id, label} | None, answer {id, label, is_first} | None, url}``.
    """
    from docsgpt.person_requests.state import answer_ref

    labels = person_labels(conn, [request.get("starter_id"), request.get("answered_by")])
    answer = request.get("answer")
    return {
        "request_id": str(request["id"]),
        "kind": request.get("kind"),
        "title": request.get("title"),
        "status": request.get("status"),
        "deadline": request.get("deadline"),
        "created_at": request.get("created_at"),
        "closed_at": request.get("closed_at"),
        "workspace": workspace_ref(conn, request),
        "source": source_ref(conn, request),
        "starter": person_ref(request.get("starter_id"), labels),
        "trigger": request.get("trigger"),
        "answered_by": person_ref(request.get("answered_by"), labels),
        "answer": answer_ref(request, answer),
        "url": request_url(request),
    }


def recipients(request: dict) -> list[str]:
    """Everyone a request's events go to: the people asked and the starter, never a team's principal."""
    people = list(request.get("asked_user_ids") or []) + [request.get("starter_id")]
    return [p for p in dict.fromkeys(people) if p and not is_principal_id(p)]


def current_recipients(request: dict) -> list[str]:
    """:func:`recipients` still in the request's team (all of them in Personal); none when it cannot be read.

    Args:
        request: The row.

    Returns:
        The people to tell now, in :func:`recipients` order.
    """
    people = recipients(request)
    team_id = request.get("team_id")
    if not team_id or not people:
        return people
    try:
        with db_readonly() as conn:
            in_team = set(TeamsRepository(conn).ids_at_least(str(team_id), "viewer"))
    except Exception:
        logger.exception("reading team %s to tell about request %s failed; nobody is told", team_id, request.get("id"))
        return []
    return [p for p in people if p in in_team]


def publish_request_event(
    event_type: str, request: dict, payload: dict, people: Optional[list[str]] = None
) -> list[str]:
    """Send a ``request.*`` event to each recipient still in the team (:func:`current_recipients`); never raises.

    The starter's copy also carries ``workflow_run_id`` and ``conversation_id``: run and chat ids go only to
    the person who started them.

    Args:
        event_type: ``request.created``, ``request.answered``, ``request.expired`` or ``request.cancelled``.
        request: The row.
        payload: :func:`event_payload` of it.
        people: Who to send it to, when the caller read :func:`current_recipients` already.

    Returns:
        The people it was sent to, for the notifications that follow.
    """
    asked = set(request.get("asked_user_ids") or [])
    scope = {"kind": "person_request", "id": str(request["id"])}
    people = current_recipients(request) if people is None else people
    for person in people:
        body = {**payload, "you_are_asked": person in asked}
        if person == request.get("starter_id"):
            body["workflow_run_id"] = request.get("workflow_run_id")
            body["conversation_id"] = request.get("conversation_id")
        try:
            publish_user_event(person, event_type, body, scope=scope)
        except Exception:
            logger.exception("publishing %s for request %s to %s failed", event_type, request.get("id"), person)
    return people


def _still_open(request: dict) -> bool:
    """Whether the request is still open as it stands now; True when it cannot be read (telling beats silence)."""
    try:
        with db_readonly() as conn:
            status = conn.execute(
                text("SELECT status FROM person_requests WHERE id = CAST(:id AS uuid)"), {"id": str(request["id"])}
            ).scalar()
    except Exception:
        logger.exception("reading request %s before announcing it failed; announcing it anyway", request.get("id"))
        return True
    return status == "open"


def announce_created(request: dict, payload: dict) -> None:
    """Tell everyone about a new request: the event to each recipient, a notification to each person asked.

    Call it after the request is committed. Never raises. A request someone already answered (or that
    closed otherwise) is not announced, and each notification first checks it is still open: a late
    ``request.created`` or "you are asked" never re-shows a settled request.

    Args:
        request: The new row.
        payload: Its :func:`event_payload`, read in the transaction that made it.
    """
    if not _still_open(request):
        return
    told = set(publish_request_event(REQUEST_CREATED, request, payload))
    body = " · ".join(p for p in (payload["workspace"]["name"], payload["source"]["name"]) if p)
    for person in request.get("asked_user_ids") or []:
        if is_principal_id(person) or person not in told:
            continue
        if not _still_open(request):
            return
        # The starter's own chat shows the request as a card: nothing while they watch it, else Open goes
        # there. Anyone else has no chat to open, only Activity.
        conversation_id = request.get("conversation_id") if person == request.get("starter_id") else None
        notify_user(
            user_id=person,
            conversation_id=str(conversation_id) if conversation_id else None,
            kind=NOTIFY_KIND,
            title=request.get("title") or "",
            body=body,
            url=f"/c/{conversation_id}" if conversation_id else request_url(request),
            request_id=str(request["id"]),
        )


def _tell_starter(request: dict, told: list[str], *, kind: str, body: str) -> None:
    """Notify the starter that their request is settled, unless the run has a chat, they settled it, or they left.

    ``told`` is who the event went to (:func:`publish_request_event`): a starter not among them is not told.
    """
    starter = request.get("starter_id")
    if not starter or is_principal_id(starter) or starter == request.get("answered_by") or starter not in told:
        return
    if request.get("conversation_id"):
        # The run goes on in that chat as a new message, which notifies on its own.
        return
    notify_user(
        user_id=str(starter),
        conversation_id=None,
        kind=kind,
        title=request.get("title") or "",
        body=body,
        url=request_url(request),
        request_id=str(request["id"]),
    )


def announce_answered(request: dict, payload: dict) -> None:
    """Tell everyone a request was answered; the starter of a run without a chat is notified too.

    Call it after the answer is committed. Never raises.

    Args:
        request: The answered row.
        payload: Its :func:`event_payload`, read in the transaction that settled it.
    """
    told = publish_request_event(REQUEST_ANSWERED, request, payload)
    answer = (payload.get("answer") or {}).get("label") or request.get("answer") or ""
    by = (payload.get("answered_by") or {}).get("label") or request.get("answered_by") or ""
    _tell_starter(request, told, kind=NOTIFY_KIND_ANSWERED, body=" · ".join(p for p in (answer, by) if p))


def announce_expired(request: dict, payload: dict) -> None:
    """Tell everyone a request expired; the starter of a run without a chat is notified too.

    Call it after the expiry is committed. Never raises.

    Args:
        request: The expired row.
        payload: Its :func:`event_payload`, read in the transaction that settled it.
    """
    told = publish_request_event(REQUEST_EXPIRED, request, payload)
    _tell_starter(request, told, kind=NOTIFY_KIND_EXPIRED, body=EXPIRED_BODY)


def announce_cancelled(request: dict, payload: dict) -> None:
    """Tell everyone a request was cancelled (the event only: the starter cancelled it). Never raises.

    Args:
        request: The cancelled row.
        payload: Its :func:`event_payload`, read in the transaction that settled it.
    """
    publish_request_event(REQUEST_CANCELLED, request, payload)

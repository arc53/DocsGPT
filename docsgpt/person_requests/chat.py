"""What the caller of a run sees of the request it waits on: the stream event at the stop, and the record after.

A run that stops at an Ask a Person step yields one ``person_request`` event
(:func:`request_event`). The chat stores its ``request`` under the message's
``metadata.person_request`` and draws the request card from it, on the live
stream and on reload alike. Outside callers (agent key, widget, public link,
``/v1``, webhook, schedule) get only the request's id, status, title and
deadline: who is asked and the workspace are for people in the app.

When the request is settled and the run carried on (or ended), the message's
``person_request`` is updated with :func:`settled_record`, so the card reads
"Approved by {name} · {time}".

Never in either: the run's state, its steps, or anything of the starter's chat.
"""

from __future__ import annotations

from typing import Any, Optional

from docsgpt.person_requests.notices import person_labels, person_ref, workspace_ref
from docsgpt.person_requests.state import answer_label
from docsgpt.storage.db.session import db_readonly

#: The stream event's ``type``.
PERSON_REQUEST_EVENT = "person_request"


def request_event(request: dict, *, trigger: str, starter_id: Optional[str]) -> dict:
    """The ``person_request`` stream event for a run that stopped to ask.

    Args:
        request: The new ``person_requests`` row.
        trigger: What started the run (``app``, ``schedule``, ``webhook``, ``api``).
        starter_id: The person who started it, if any.

    Returns:
        ``{"type": "person_request", "request": {...}}`` (see :func:`request_view`).
    """
    return {"type": PERSON_REQUEST_EVENT, "request": request_view(request, trigger=trigger, starter_id=starter_id)}


def request_view(request: dict, *, trigger: str, starter_id: Optional[str]) -> dict:
    """What the run's caller is told of the request it waits on.

    Everyone: ``{id, status, title, deadline}``. A run started in the app
    adds what the chat's card draws: ``kind, message, answers, fields,
    created_at, node_id, workflow_run_id, ask, asked [{user_id, label}],
    workspace {id, name}, you_are_asked`` (whether the person chatting may
    answer it there).

    Args:
        request: The ``person_requests`` row.
        trigger: What started the run.
        starter_id: The person who started it, if any.

    Returns:
        dict: The view.
    """
    view: dict[str, Any] = {
        "id": str(request["id"]),
        "status": request.get("status") or "open",
        "title": request.get("title") or "",
        "deadline": request.get("deadline"),
    }
    if trigger != "app":
        return view
    asked = [str(u) for u in request.get("asked_user_ids") or []]
    try:
        with db_readonly() as conn:
            labels = person_labels(conn, asked)
            workspace = workspace_ref(conn, request)
    except Exception:
        labels = {u: u for u in asked}
        workspace = {"id": str(request["team_id"]) if request.get("team_id") else None, "name": ""}
    view.update(
        {
            "kind": request.get("kind"),
            "message": request.get("message") or "",
            "answers": list(request.get("answers") or []),
            "fields": list(request.get("fields") or []),
            "created_at": request.get("created_at"),
            "node_id": request.get("node_id"),
            "workflow_run_id": str(request["workflow_run_id"]) if request.get("workflow_run_id") else None,
            "ask": dict(request.get("ask") or {}),
            "asked": [person_ref(u, labels) for u in asked],
            "workspace": workspace,
            "you_are_asked": bool(starter_id) and starter_id in asked,
        }
    )
    return view


def waiting_view(request: Any) -> dict:
    """What an outside caller's answer says when the workflow stopped to ask a person.

    The run is saved ``waiting`` and goes on once someone answers in the app.
    Nothing calls the caller back and there is no endpoint to poll: the answer
    only names the wait. ``/api/answer`` returns it as ``waiting``, ``/v1`` as
    ``docsgpt.waiting`` (a ``{"type": "waiting", ...}`` extension chunk when streaming).

    Args:
        request: The ``person_request`` event's ``request``.

    Returns:
        ``{status: "waiting", request_id, title, deadline}``.
    """
    request = request if isinstance(request, dict) else {}
    return {
        "status": "waiting",
        "request_id": request.get("id"),
        "title": request.get("title"),
        "deadline": request.get("deadline"),
    }


def settled_record(request: dict, labels: Optional[dict] = None) -> dict:
    """What a settled request adds to the chat's stored ``person_request``.

    Args:
        request: The settled ``person_requests`` row.
        labels: ``{user_id: label}`` for who answered; read when None.

    Returns:
        ``{status, closed_at, answer {id, label} | None, answered_by {user_id, label} | None, answered_at,
        comment}``.
    """
    answered_by = request.get("answered_by")
    if labels is None and answered_by:
        try:
            with db_readonly() as conn:
                labels = person_labels(conn, [answered_by])
        except Exception:
            labels = {}
    handle = request.get("answer")
    return {
        "status": request.get("status"),
        "closed_at": request.get("closed_at"),
        "answer": {"id": handle, "label": answer_label(request, handle)} if handle else None,
        "answered_by": person_ref(answered_by, labels or {}),
        "answered_at": request.get("answered_at"),
        "comment": request.get("comment") or None,
    }

"""A request as the API shows it to one person.

What a person asked may see: the message, the answers and fields, the
details a tool request carries, who else was asked, the deadline, who
started it, where it comes from, and once settled who answered, when, with
what and their comment. Never the starter's chat or the run's trace: the run
and chat ids are added only for the starter (runs are readable only by the
person who started them).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Connection

from docsgpt.person_requests.asked import may_answer
from docsgpt.person_requests.notices import person_labels, person_ref, source_ref, workspace_ref
from docsgpt.person_requests.state import answer_ref, deadline_passed


def serialize_request(
    conn: Connection,
    request: dict,
    viewer_id: Optional[str],
    *,
    now: Optional[datetime] = None,
    workspace: Optional[dict] = None,
    source: Optional[dict] = None,
) -> dict:
    """The API detail of a request, for ``viewer_id`` (who must be allowed to see it: ``asked.may_view``).

    Args:
        conn: Open connection, to read names and the viewer's role.
        request: The ``person_requests`` row.
        viewer_id: Who reads it.
        now: The time its deadline is checked against (an answer's or a cancel's own); now otherwise.
        workspace: Its ``workspace_ref``, when the caller has it (an event payload's); read here otherwise.
        source: Its ``source_ref``, likewise.

    Returns:
        dict: The detail JSON (see ``CONTRACT.md``).
    """
    open_now = request.get("status") == "open" and not deadline_passed(request, now or datetime.now(timezone.utc))
    asked_ids = list(request.get("asked_user_ids") or [])
    labels = person_labels(conn, [*asked_ids, request.get("starter_id"), request.get("answered_by")])
    is_starter = bool(viewer_id) and viewer_id == request.get("starter_id")
    is_asked = bool(viewer_id) and viewer_id in asked_ids
    answer = request.get("answer")
    ask = request.get("ask") if isinstance(request.get("ask"), dict) else {}
    out = {
        "id": str(request["id"]),
        "kind": request.get("kind"),
        "status": request.get("status"),
        "title": request.get("title"),
        "message": request.get("message") or "",
        "answers": [
            {"label": a.get("label"), "sourceHandle": a.get("sourceHandle")}
            for a in request.get("answers") or []
            if isinstance(a, dict)
        ],
        "fields": list(request.get("fields") or []),
        "details": dict(request.get("details") or {}),
        "workspace": workspace if workspace is not None else workspace_ref(conn, request),
        "source": source if source is not None else source_ref(conn, request),
        "asked": [person_ref(u, labels) for u in asked_ids],
        # The rule as applied, for "Waiting for an Admin of {team}"; who it named is ``asked``.
        "ask": {"mode": ask.get("mode"), "role": ask.get("role")},
        "starter": person_ref(request.get("starter_id"), labels),
        "trigger": request.get("trigger"),
        "deadline": request.get("deadline"),
        "created_at": request.get("created_at"),
        "closed_at": request.get("closed_at"),
        "answer": answer_ref(request, answer),
        "answered_by": person_ref(request.get("answered_by"), labels),
        "answered_at": request.get("answered_at"),
        "comment": request.get("comment"),
        "field_values": request.get("field_values"),
        "you": {
            "asked": is_asked,
            "is_starter": is_starter,
            "can_answer": open_now and is_asked and may_answer(conn, request, viewer_id),
            "can_cancel": open_now and is_starter,
        },
    }
    if is_starter:
        out["workflow_run_id"] = request.get("workflow_run_id")
        out["conversation_id"] = request.get("conversation_id")
    return out

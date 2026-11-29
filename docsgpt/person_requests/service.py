"""Making a request: who is asked, until when, the row, and the notices."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from docsgpt.agents.workflows.schemas import wait_seconds
from docsgpt.person_requests.asked import resolve_asked
from docsgpt.person_requests.notices import announce_created, event_payload
from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository
from docsgpt.storage.db.session import db_session
from docsgpt.workspaces.principal import team_of_principal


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
) -> dict:
    """Make a request and tell the people it asks.

    Works out who is asked (``resolve_asked``) in the workspace of ``owner_id``
    (a team's principal: that team; a person: Personal), sets the deadline
    from ``wait``, inserts the row in its own short transaction, then, once
    committed, sends ``request.created`` to everyone asked and the starter and
    a notification to everyone asked (``notices.announce_created``).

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

    Returns:
        dict: The new ``person_requests`` row, as committed.

    Raises:
        ValueError: An unknown ``wait``, kind or trigger, or nobody to ask (a Personal owner that is not a
            person).
        sqlalchemy.exc.IntegrityError: The run already waits on an open request.
    """
    moment = now or datetime.now(timezone.utc)
    deadline = moment + timedelta(seconds=wait_seconds(wait))
    team_id = team_of_principal(owner_id)
    with db_session() as conn:
        asked = resolve_asked(
            conn, ask, team_id=team_id, owner_id=owner_id, starter_id=starter_id, trigger=trigger
        )
        request = PersonRequestsRepository(conn).create(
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
        )
        payload = event_payload(conn, request)
    announce_created(request, payload)
    return request

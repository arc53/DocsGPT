"""Tell the person a paused chat turn waits on: an approval or the assistant's questions.

A turn that pauses for a person (a tool call to approve, questions to answer)
goes through :func:`~docsgpt.notifications.notify.notify_user`: nothing when
the person is watching the chat, a toast when a tab is open, a push when none
is, and the chat is marked unread unless they are watching it. One notice per
turn: a turn paused on both an approval and questions is notified as an
approval.

An approval also keeps its ``tool.approval.required`` event, sent whatever the
person's presence: the app's approval toast and Activity read it from the
event backlog, and ``tool.approval.cleared`` retracts it. Its payload names the
chat (``conversation_name``) and the workspace it lives in (``workspace``:
``{id, name}``, both None for Personal). Its
``notification.created`` twin is not drawn as a second toast (the app skips
the ``tool_approval`` kind there).

A client tool pause (``requires_client_execution``) is resolved by the client,
so nobody is told about it; nor about questions put to an outside caller (an
API key or widget client that draws forms answers them itself).
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Mapping, Optional

from sqlalchemy import text

from docsgpt.agents.tools.ask_user import AWAITING_ANSWER, question_payload
from docsgpt.events.publisher import publish_user_event
from docsgpt.notifications.kinds import plain_preview
from docsgpt.notifications.notify import notify_user
from docsgpt.storage.db.base_repository import looks_like_uuid

logger = logging.getLogger(__name__)

#: The ``notify_user`` kind of a turn waiting for a tool call to be approved.
TOOL_APPROVAL = "tool_approval"
#: The ``notify_user`` kind of a turn waiting for answers to the assistant's questions.
QUESTION = "question"

#: The event the approval toast reads.
TOOL_APPROVAL_REQUIRED = "tool.approval.required"

AWAITING_APPROVAL = "awaiting_approval"

# What an approval event keeps of each call: its full arguments stay in pending_tool_state, so a
# multi-MB argument can't blow out the per-event payload cap.
_CALL_KEYS = ("call_id", "tool_name", "action_name", "name")


def notify_paused_turn(
    *,
    user_id: Optional[str],
    conversation_id: Optional[str],
    message_id: Optional[str],
    pending_tool_calls: List[Dict[str, Any]],
    outside_caller: bool = False,
) -> None:
    """Tell the person a paused turn waits on; never raises.

    Call it only once the paused state is saved: the notice leads to the chat,
    whose approve or answer needs that state.

    Args:
        user_id: Who the turn waits on (the paused state's owner).
        conversation_id: The chat.
        message_id: The paused turn's message row, if any.
        pending_tool_calls: The calls the turn paused on.
        outside_caller: The turn was asked through the agent's API key or
            widget; that caller answers its own questions.
    """
    if not user_id or not conversation_id:
        return
    calls = [call for call in pending_tool_calls or [] if isinstance(call, Mapping)]
    waiting = [call for call in calls if call.get("pause_type") == AWAITING_APPROVAL]
    approvals = [call for call in waiting if not call.get("connection_required")]
    questions = [] if outside_caller else [call for call in calls if call.get("pause_type") == AWAITING_ANSWER]
    if not approvals and not questions:
        # A Connect card still needs its owner, but a real decision or
        # question leads a mixed turn in Activity and in its one notice.
        approvals = waiting
        if not approvals:
            return
    conversation_id = str(conversation_id)
    try:
        chat = _chat_of(conversation_id)
    except Exception:
        # The notice still goes out, unnamed: the toast falls back to a generic name.
        logger.exception("reading the paused chat %s failed", conversation_id)
        chat = {}
    try:
        if approvals:
            publish_user_event(
                str(user_id),
                TOOL_APPROVAL_REQUIRED,
                {
                    "conversation_id": conversation_id,
                    "message_id": message_id,
                    "pending_tool_calls": [
                        {key: call.get(key) for key in _CALL_KEYS if call.get(key) is not None} for call in approvals
                    ],
                    # The toast names the chat and its workspace from here, not from the
                    # open workspace's chat list (a team chat seen from Personal isn't in it).
                    "conversation_name": chat.get("name"),
                    "workspace": {"id": chat.get("team_id"), "name": chat.get("team_name")},
                },
                scope={"kind": "conversation", "id": conversation_id},
            )
        notify_user(
            user_id=str(user_id),
            conversation_id=conversation_id,
            kind=TOOL_APPROVAL if approvals else QUESTION,
            title=chat.get("name") or "",
            body=_approval_body(approvals) if approvals else _question_body(questions[0]),
            url=f"/c/{conversation_id}",
        )
    except Exception:
        logger.exception("notifying the paused turn in %s failed", conversation_id)


def _approval_body(calls: List[Mapping[str, Any]]) -> str:
    """The actions waiting for approval, as a short line ("send_email waits for your approval")."""
    names: List[str] = []
    for call in calls:
        name = call.get("action_name") or call.get("name") or call.get("tool_name")
        if name and str(name) not in names:
            names.append(str(name))
    if not names:
        return "A tool call waits for your approval."
    verb = "waits" if len(names) == 1 else "wait"
    return plain_preview(f"{', '.join(names)} {verb} for your approval.")


def _question_body(call: Mapping[str, Any]) -> str:
    """The question's lead-in line, else its first question, as plain text."""
    payload = question_payload(call)
    message = payload.get("message")
    if isinstance(message, str) and message.strip():
        return plain_preview(message)
    for question in payload.get("questions") or []:
        if isinstance(question, Mapping) and isinstance(question.get("text"), str) and question["text"].strip():
            return plain_preview(question["text"])
    return ""


def _chat_of(conversation_id: str) -> Dict[str, Any]:
    """The chat's name and the team workspace it lives in.

    Args:
        conversation_id: The chat's id.

    Returns:
        ``{"name", "team_id", "team_name"}`` (the team ones None for a
        Personal chat), or ``{}`` when there is no such chat.
    """
    from docsgpt.storage.db.session import db_readonly

    if not looks_like_uuid(conversation_id):
        return {}
    with db_readonly() as conn:
        row = conn.execute(
            text(
                "SELECT c.name, c.team_id, t.name AS team_name FROM conversations c "
                "LEFT JOIN teams t ON t.id = c.team_id WHERE c.id = CAST(:id AS uuid)"
            ),
            {"id": conversation_id},
        ).mappings().first()
    if row is None:
        return {}
    return {
        "name": row["name"],
        "team_id": str(row["team_id"]) if row["team_id"] else None,
        "team_name": row["team_name"],
    }

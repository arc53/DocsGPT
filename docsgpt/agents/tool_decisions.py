"""Who approved or denied a tool call that waited for approval, and when.

A paused turn resumes with the decisions of whoever sent them: a person in the
app (or on the agent's public link), or a request carrying the agent's API key
(a widget, an API client, ``/v1``). The resume knows which
(:meth:`ToolDecider.for_resume`); :func:`record_tool_decision` writes each
decision on the call's ``tool_call_attempts`` row and to the audit trail
(``tool_call.approved`` / ``tool_call.denied``). A key is recorded as the key,
never as the agent's owner, who did not decide anything. A person's decision
sent with one of their personal access tokens is theirs, and its audit event
says it came through that token (``via``, ``token_id``): the journal row's
``decided_by_kind`` only knows a person or a key.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from docsgpt.agents.tool_executor import _journal_key, _parent_column
from docsgpt.core.run_budget import is_budget_exhausted
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.auth_events import SYSTEM_ACTOR_API_KEY
from docsgpt.storage.db.repositories.tool_call_attempts import (
    DECIDED_BY_API_KEY,
    DECIDED_BY_USER,
    ToolCallAttemptsRepository,
)
from docsgpt.storage.db.session import db_session

logger = logging.getLogger(__name__)

#: The audit event of an approved call.
TOOL_CALL_APPROVED_EVENT = "tool_call.approved"

#: The audit event of a denied call (a call the resume left unanswered is denied too).
TOOL_CALL_DENIED_EVENT = "tool_call.denied"

APPROVED = "approved"
DENIED = "denied"

#: The audit ``via`` of a decision sent with a personal access token.
VIA_PERSONAL_ACCESS_TOKEN = "personal_access_token"

#: The pause a decision answers; other paused calls (client calls, questions) are not approvals.
_AWAITING_APPROVAL = "awaiting_approval"


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class ToolDecider:
    """Who decided a resumed turn's approvals, and when.

    Attributes:
        kind: :data:`DECIDED_BY_USER` (a person) or :data:`DECIDED_BY_API_KEY`.
        user_id: The person's user id; None for an API key.
        at: When the resume that carried the decisions was taken.
        token_id: The person's personal access token the decisions came
            with; None for a signed-in session (or a key).
    """

    kind: str
    user_id: Optional[str]
    at: datetime = field(default_factory=_now)
    token_id: Optional[str] = None

    @classmethod
    def for_resume(
        cls,
        *,
        by_api_key: bool,
        user_id: Optional[str],
        at: Optional[datetime] = None,
        token_id: Optional[str] = None,
    ) -> "ToolDecider":
        """The decider of a resume request.

        Args:
            by_api_key: The request reached the agent with its key on someone
                else's behalf (``is_external_api_caller``, or a ``/v1`` call).
            user_id: The signed-in person sending it; ignored for a key.
            at: When the decision was taken; now when omitted.
            token_id: The personal access token the person sent it with, if
                any; ignored for a key.

        Returns:
            The decider.
        """
        moment = at or _now()
        if by_api_key:
            return cls(kind=DECIDED_BY_API_KEY, user_id=None, at=moment)
        return cls(kind=DECIDED_BY_USER, user_id=user_id, at=moment, token_id=token_id or None)

    @property
    def actor(self) -> str:
        """The audit actor: the person, or :data:`SYSTEM_ACTOR_API_KEY`."""
        if self.kind == DECIDED_BY_USER and self.user_id:
            return self.user_id
        return SYSTEM_ACTOR_API_KEY


def _uuid_or_none(value: Any) -> Optional[str]:
    return str(value) if value and looks_like_uuid(str(value)) else None


def _decider_for(executor: Any, pending: Mapping[str, Any]) -> Optional[ToolDecider]:
    """Who decided this call: its own decider when it has one, else the turn's (None: nobody decided it).

    A paused turn of a run nobody watches asks about its calls one request at a
    time, and each may be answered by someone else (``executor.tool_deciders``).

    Args:
        executor: The resumed turn's ``ToolExecutor``.
        pending: The paused call.

    Returns:
        The decider, or None when nobody decided it.
    """
    deciders = getattr(executor, "tool_deciders", None)
    if isinstance(deciders, dict):
        own = deciders.get(str(pending.get("call_id") or ""))
        if own is not None:
            return own
    return getattr(executor, "tool_decider", None)


def record_tool_decision(
    executor: Any,
    pending: Mapping[str, Any],
    decision: str,
    *,
    error: Optional[str] = None,
    not_run: Optional[str] = None,
) -> None:
    """Record who approved or denied a paused call, on its journal row and in the audit trail.

    An approval stamps the row the call ran under (the executor journals it
    while running it, so call this after). A denial writes the call's row
    itself, as a failed call carrying ``error``: it never ran. An approval of
    a call that may no longer run (its tool switched off while it waited)
    stamps the failed row the refusal journaled, and the audit event says why
    (``not_run``). Only a call
    that waited for approval is a decision, and only a resume that knows who
    sent it (``executor.tool_decider``) records one. Best-effort: a failed
    write is logged and never fails the turn.

    Args:
        executor: The resumed turn's ``ToolExecutor``.
        pending: The paused call, as the pause saved it.
        decision: :data:`APPROVED` or :data:`DENIED`.
        error: What the model was told for a denied call.
        not_run: Why an approved call did not run after all, when it did not.
    """
    decider = _decider_for(executor, pending)
    if not isinstance(decider, ToolDecider) or pending.get("pause_type") != _AWAITING_APPROVAL:
        return
    if decider.kind == DECIDED_BY_USER and not decider.user_id:
        return
    call_id = str(pending.get("call_id") or "")
    message_id = getattr(executor, "message_id", None)
    conversation_id = getattr(executor, "conversation_id", None)
    team_id = getattr(executor, "workspace_team_id", None)
    user = getattr(executor, "user", None)
    agent_id = _uuid_or_none(getattr(executor, "agent_id", None))
    tool_name = pending.get("tool_name") or "unknown"
    action_name = pending.get("action_name") or pending.get("llm_name") or pending.get("name") or ""
    key = _journal_key(call_id, message_id, getattr(executor, "journal_scope", None))
    try:
        from docsgpt.api.audit import record_event

        with db_session() as conn:
            repo = ToolCallAttemptsRepository(conn)
            journaled = False
            try:
                # A savepoint: a journal write that fails (its message gone,
                # say) rolls back alone, and the audit event is still written.
                with conn.begin_nested():
                    if decision == APPROVED:
                        journaled = repo.stamp_decision(
                            key, APPROVED, decided_by=decider.user_id, decided_by_kind=decider.kind,
                            decided_at=decider.at, user_id=user,
                        )
                    else:
                        journaled = repo.record_denied(
                            key, tool_name, action_name, pending.get("arguments") or {}, error or "",
                            decided_by=decider.user_id, decided_by_kind=decider.kind, decided_at=decider.at,
                            tool_id=_uuid_or_none(pending.get("tool_id")), message_id=_parent_column(message_id),
                            user_id=user, agent_id=agent_id,
                        )
            except Exception as exc:
                if is_budget_exhausted(exc):
                    raise
                logger.warning("journaling the %s decision on tool call %s failed", decision, key, exc_info=True)
            if not journaled:
                logger.info("tool call %s: no journal row took the %s decision", key, decision)
            record_event(
                conn,
                TOOL_CALL_APPROVED_EVENT if decision == APPROVED else TOOL_CALL_DENIED_EVENT,
                actor=decider.actor,
                call_id=call_id,
                tool_name=tool_name,
                action_name=action_name,
                agent_id=agent_id,
                conversation_id=str(conversation_id) if conversation_id else None,
                team_id=str(team_id) if team_id else None,
                decided_by_kind=decider.kind,
                via=VIA_PERSONAL_ACCESS_TOKEN if decider.token_id else None,
                token_id=decider.token_id,
                not_run=not_run,
            )
    except Exception as exc:
        if is_budget_exhausted(exc):
            raise
        logger.warning("recording the %s decision on tool call %s failed", decision, key, exc_info=True)

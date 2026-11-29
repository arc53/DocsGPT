"""Whether an approved call may still run, read again at the moment it was approved.

A paused turn saves its tools (``tools_dict``) and runs an approved call from
that copy, which can be up to 30 minutes old. What gates the call is read
again from the stored tool row, and nothing else is rebuilt: the row still
exists, the action is not set to Off (``active`` false) and, in an agentless
chat, the tool is still switched into the person's chats (its own ``status``
for their own tool, their "In my chats" switch for a shared or team one). An
agent runs the tools it lists whatever their chat switch, so for an agent only
the row and the action are checked.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping, Optional

from docsgpt.agents.default_tools import is_synthesized_tool_id
from docsgpt.connectors.permissions import PERMISSION_OFF, action_permission, tool_actions
from docsgpt.core.run_budget import is_budget_exhausted
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.user_tool_preferences import UserToolPreferencesRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from docsgpt.storage.db.session import db_readonly

logger = logging.getLogger(__name__)

#: The tool's row was deleted while the call waited.
TOOL_REMOVED = "This tool was removed before the call was approved."

#: The tool was switched out of the person's chats while the call waited.
TOOL_SWITCHED_OFF = "This tool was switched off before the call was approved."

#: The action was set to Off, or taken off the tool, while the call waited.
ACTION_SWITCHED_OFF = "This action was switched off before the call was approved."

#: The tool's current settings could not be read, so the call was not run.
TOOL_NOT_CHECKED = "This tool's current settings could not be checked, so the call was not run."


def _action_names(tool: Mapping[str, Any]) -> set:
    return {a.get("name") for a in tool_actions(dict(tool)) if isinstance(a, dict)}


def approved_call_refusal(executor: Any, tools_dict: Mapping[str, Any], pending: Mapping[str, Any]) -> Optional[str]:
    """Why an approved call must not run after all, or None when it may.

    Only a tool with a stored row (a ``user_tools`` UUID) is checked: a
    built-in or client-side tool has no switch to read here. A failed read
    refuses the call rather than run it unchecked.

    Args:
        executor: The resumed turn's ``ToolExecutor`` (``user``, ``agent_id``,
            ``allowed_tool_ids``).
        tools_dict: The tools saved at the pause.
        pending: The paused call (``tool_id`` is its key in ``tools_dict``).

    Returns:
        The reason, worded for the person and the model, or None.
    """
    tool = tools_dict.get(str(pending.get("tool_id"))) if isinstance(tools_dict, Mapping) else None
    if not isinstance(tool, Mapping) or tool.get("client_side"):
        return None
    row_id = str(tool.get("id") or "")
    if not looks_like_uuid(row_id) or is_synthesized_tool_id(row_id):
        return None
    user = getattr(executor, "user", None)
    agentless = not getattr(executor, "agent_id", None) and getattr(executor, "allowed_tool_ids", None) is None
    try:
        with db_readonly() as conn:
            row = UserToolsRepository(conn).get_by_id(row_id)
            in_chat_ids = None
            if row is not None and agentless and row.get("user_id") != user:
                in_chat_ids = {str(i) for i in UserToolPreferencesRepository(conn).list_in_chat_tool_ids(user)}
    except Exception as exc:
        if is_budget_exhausted(exc):
            raise
        logger.exception("re-reading tool %s at approval failed", row_id)
        return TOOL_NOT_CHECKED
    if row is None:
        return TOOL_REMOVED
    if agentless:
        switched_on = bool(row.get("status")) if in_chat_ids is None else row_id in in_chat_ids
        if not switched_on:
            return TOOL_SWITCHED_OFF
    action_name = pending.get("action_name")
    action = next((a for a in tool_actions(dict(row)) if a.get("name") == action_name), None)
    if action is None:
        # Gone from the row; refused only when the saved copy had it, as a
        # tool that lists no actions of its own has nothing to compare.
        return ACTION_SWITCHED_OFF if action_name in _action_names(tool) else None
    if action_permission(action) == PERMISSION_OFF:
        return ACTION_SWITCHED_OFF
    return None

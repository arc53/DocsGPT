"""Whether an approved call may still run at the moment it was approved.

A chat resume checks its restored live tools against the saved approval,
then checks again at dispatch. Other continuations check the stored tool
row against the saved copy: the row still
exists, the action is not set to Off (``active`` false) and, in an agentless
chat, the tool is still switched into the person's chats (its own ``status``
for their own tool, their "In my chats" switch for a shared or team one). An
agent runs the tools it lists whatever their chat switch, so for an agent only
the row and the action are checked.

A built-in tool (a synthesized id, such as Code Executor) has no row: only
whether the run still has it is checked, the agent or workflow node still
listing it, or the person not having switched it off for their chats.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping, Optional

from docsgpt.agents.chat_pause import ChatResume

from docsgpt.agents.default_tools import (
    disabled_default_tools,
    is_synthesized_tool_id,
    resolve_tool_by_id,
    synthesized_tool_name_for_id,
)
from docsgpt.connectors.permissions import PERMISSION_OFF, action_permission, tool_actions
from docsgpt.core.run_budget import is_budget_exhausted
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.user_tool_preferences import UserToolPreferencesRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from docsgpt.storage.db.repositories.users import UsersRepository
from docsgpt.storage.db.session import db_readonly

logger = logging.getLogger(__name__)

#: The tool's row was deleted while the call waited.
TOOL_REMOVED = "This tool was removed before the call was approved."

#: The tool was switched out of the person's chats while the call waited.
TOOL_SWITCHED_OFF = "This tool was switched off before the call was approved."

#: The action was set to Off, or taken off the tool, while the call waited.
ACTION_SWITCHED_OFF = "This action was switched off before the call was approved."

#: The agent no longer lists the tool (or is gone) since the call waited.
TOOL_NOT_ON_AGENT = "This tool was taken off the agent before the call was approved."

#: The tool is no longer shared with whoever the turn runs as.
TOOL_NO_ACCESS = "This tool is no longer shared for this use, so the call was not run."

#: The tool's current settings could not be read, so the call was not run.
TOOL_NOT_CHECKED = "This tool's current settings could not be checked, so the call was not run."


def _action_names(tool: Mapping[str, Any]) -> set:
    return {a.get("name") for a in tool_actions(dict(tool)) if isinstance(a, dict)}


def _agent_refusal(conn: Any, agent_id: str, row: Mapping[str, Any]) -> Optional[str]:
    """Why the agent may no longer run the tool: not listed, or no longer reached. None when it may.

    An agent migrated from Mongo can still list the tool by its legacy
    24-hex id (until someone re-saves it); the run resolves that id to the
    row, so the row's ``legacy_mongo_id`` counts as listing it too.

    Args:
        conn: Open database connection.
        agent_id: The agent's id (UUID or legacy id).
        row: The tool's stored ``user_tools`` row.

    Returns:
        The reason, or None when the agent may run the tool.
    """
    agents = AgentsRepository(conn)
    agent = agents.get_by_id(agent_id) or agents.get_by_legacy_id(agent_id)
    if not agent:
        return TOOL_NOT_ON_AGENT
    keys = {str(row.get("id")).lower()}
    if row.get("legacy_mongo_id"):
        keys.add(str(row["legacy_mongo_id"]).lower())
    listed = next((str(t) for t in agent.get("tools") or [] if str(t).lower() in keys), None)
    if listed is None:
        return TOOL_NOT_ON_AGENT
    # Lazy: docsgpt.api's package import pulls in every route module.
    from docsgpt.api.user.resource_access import resolve_holder_tool

    holder = {**agent, "user_id": agent.get("user_id") or agent.get("user")}
    # Resolved through the listed id, as the run resolves it.
    reached, _access = resolve_holder_tool(conn, "agent", holder, listed, tools_repo=UserToolsRepository(conn))
    return None if reached is not None and str(reached.get("id")) == str(row.get("id")) else TOOL_NO_ACCESS


def _synthesized_refusal(executor: Any, tool_id: str) -> Optional[str]:
    """Why a built-in tool (a synthesized id, no stored row) may no longer run, or None when it may.

    An agent must still list the id and a workflow node must still have it
    among its tools; in an agentless chat the person must not have switched
    the default tool off for their chats since the call waited.

    Args:
        executor: The resumed turn's ``ToolExecutor``.
        tool_id: The tool's synthesized id.

    Returns:
        The reason, or None when the run may still use the tool.
    """
    allowed = getattr(executor, "allowed_tool_ids", None)
    agent_id = getattr(executor, "agent_id", None)
    if not agent_id and allowed is not None:
        return None if tool_id in {str(t).lower() for t in allowed} else TOOL_NOT_ON_AGENT
    with db_readonly() as conn:
        if agent_id:
            agents = AgentsRepository(conn)
            agent = agents.get_by_id(str(agent_id)) or agents.get_by_legacy_id(str(agent_id))
            listed = {str(t).lower() for t in (agent or {}).get("tools") or []}
            return None if tool_id in listed else TOOL_NOT_ON_AGENT
        user = getattr(executor, "user", None)
        user_doc = UsersRepository(conn).get(user) if user else None
    name = synthesized_tool_name_for_id(tool_id)
    return TOOL_SWITCHED_OFF if name in disabled_default_tools(user_doc) else None


def approved_call_refusal(executor: Any, tools_dict: Mapping[str, Any], pending: Mapping[str, Any]) -> Optional[str]:
    """Why an approved call must not run after all, or None when it may.

    A tool with a stored row (a ``user_tools`` UUID) is checked in full; a
    built-in one (a synthesized id) only for whether the run still has it;
    a client-side tool has nothing to read here. A failed read refuses the
    call rather than run it unchecked.

    Args:
        executor: The resumed turn's ``ToolExecutor`` (``user``, ``agent_id``,
            ``allowed_tool_ids``).
        tools_dict: The tools saved at the pause.
        pending: The paused call (``tool_id`` is its key in ``tools_dict``).

    Returns:
        The reason, worded for the person and the model, or None.
    """
    resume = getattr(executor, "chat_resume", None)
    if isinstance(resume, ChatResume):
        return resume.refusal(executor, tools_dict, pending)
    tool = tools_dict.get(str(pending.get("tool_id"))) if isinstance(tools_dict, Mapping) else None
    if not isinstance(tool, Mapping) or tool.get("client_side"):
        return None
    row_id = str(tool.get("id") or "")
    if not looks_like_uuid(row_id):
        return None
    if is_synthesized_tool_id(row_id):
        try:
            return _synthesized_refusal(executor, row_id.lower())
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.exception("re-reading built-in tool %s at approval failed", row_id)
            return TOOL_NOT_CHECKED
    user = getattr(executor, "user", None)
    agent_id = getattr(executor, "agent_id", None)
    agentless = not agent_id and getattr(executor, "allowed_tool_ids", None) is None
    access_refusal = None
    try:
        with db_readonly() as conn:
            repo = UserToolsRepository(conn)
            row = repo.get_by_id(row_id)
            in_chat_ids = None
            if row is not None and agent_id:
                access_refusal = _agent_refusal(conn, str(agent_id), row)
            elif row is not None and agentless and row.get("user_id") != user:
                in_chat_ids = {str(i) for i in UserToolPreferencesRepository(conn).list_in_chat_tool_ids(user)}
                # The in-chat list keeps a switch after its share is revoked:
                # the access is checked again, as the chat's own tools are.
                if row_id in in_chat_ids and resolve_tool_by_id(row_id, user, user_tools_repo=repo) is None:
                    access_refusal = TOOL_NO_ACCESS
    except Exception as exc:
        if is_budget_exhausted(exc):
            raise
        logger.exception("re-reading tool %s at approval failed", row_id)
        return TOOL_NOT_CHECKED
    if row is None:
        return TOOL_REMOVED
    if access_refusal:
        return access_refusal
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

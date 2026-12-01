"""The audit trail of tool action permissions.

An action's permission (``always`` / ``ask`` / ``off``, see
:mod:`docsgpt.connectors.permissions`) decides whether a person approves a
call before it runs. Anyone with ``edit`` on a tool may change it, so every
route that writes it records each change here, by diffing the row before and
after the write.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from sqlalchemy import Connection

from docsgpt.api.audit import record_event
from docsgpt.connectors.permissions import PERMISSION_ALWAYS, PERMISSION_ASK, action_permission, tool_actions
from docsgpt.workspaces.principal import team_of_principal

PERMISSION_CHANGED = "tool.action_permission_changed"


def _permissions(tool: Mapping[str, Any]) -> dict[str, str]:
    return {
        action["name"]: action_permission(action)
        for action in tool_actions(dict(tool))
        if isinstance(action.get("name"), str)
    }


def _tool_switch(tool: Mapping[str, Any]) -> str:
    """The tool's own approval switch (``config.require_approval``), which makes every action ask."""
    config = tool.get("config")
    on = isinstance(config, dict) and bool(config.get("require_approval"))
    return PERMISSION_ASK if on else PERMISSION_ALWAYS


def record_permission_changes(
    conn: Connection,
    *,
    actor: Optional[str],
    before: Mapping[str, Any],
    after: Mapping[str, Any],
) -> int:
    """Record one audit event per action whose permission the write changed.

    Actions present on only one side (added or dropped by a rediscovery) are
    not changes of a permission and record nothing. A change of the tool's own
    approval switch is recorded once, with ``scope`` ``tool`` and no action.

    Args:
        conn: Open connection inside the write's transaction.
        actor: Who made the change.
        before: The tool row as stored before the write.
        after: The fields the write stores (``actions``, ``config``); any
            left out are taken from ``before``.

    Returns:
        The number of events recorded.
    """
    merged = {**before, **after}
    owner_id = str(before.get("user_id") or "") or None
    common = {
        "tool_id": str(before.get("id") or "") or None,
        "tool_type": before.get("name"),
        "tool_name": merged.get("display_name") or merged.get("custom_name") or before.get("name"),
        "owner_id": owner_id,
        "team_id": team_of_principal(owner_id),
    }
    old = _permissions(before)
    recorded = 0
    for name, permission in _permissions(merged).items():
        if name in old and old[name] != permission:
            record_event(conn, PERMISSION_CHANGED, actor=actor, action=name,
                         **{"from": old[name], "to": permission}, **common)
            recorded += 1
    old_switch, new_switch = _tool_switch(before), _tool_switch(merged)
    if old_switch != new_switch:
        record_event(conn, PERMISSION_CHANGED, actor=actor, scope="tool",
                     **{"from": old_switch, "to": new_switch}, **common)
        recorded += 1
    return recorded

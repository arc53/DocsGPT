"""The audit trail of tool changes: added, updated, settings, actions, switched, deleted.

Every route that writes a ``user_tools`` row records what it did here, in the
write's transaction. A change of an action's permission (or of the tool's own
approval switch) is recorded by :mod:`docsgpt.api.user.tools.permission_audit`
instead, so the diffs below leave the permission flags out: a save that only
changes a permission records that one event, not a second.

A tool's config holds its secrets, so no value of it is ever recorded: a
settings change names the fields it changed, and a secret entered again is
named, never shown.
"""

from __future__ import annotations

import uuid
from typing import Any, Mapping, Optional

from sqlalchemy import Connection

from docsgpt.agents.tool_executor import API_TOOL_SECRET_SECTIONS, API_TOOL_SECRETS_KEY
from docsgpt.api.audit import record_event
from docsgpt.connectors.permissions import tool_actions
from docsgpt.workspaces.principal import team_of_principal

TOOL_CREATED = "tool.created"
TOOL_UPDATED = "tool.updated"
TOOL_CONFIG_CHANGED = "tool.config_changed"
TOOL_ACTIONS_CHANGED = "tool.actions_changed"
TOOL_STATUS_CHANGED = "tool.status_changed"
TOOL_DELETED = "tool.deleted"

# Where the permission lives on an action; its changes are audited on their own.
_PERMISSION_FLAGS = ("active", "require_approval")
# Config keys that hold sealed secrets (fresh ciphertext on every save) or a
# permission: never compared, never named.
_UNCOMPARED_CONFIG_KEYS = frozenset({
    "encrypted_credentials", "has_encrypted_credentials", API_TOOL_SECRETS_KEY, "require_approval",
})
# An MCP server's sign-in handle: a new value is a new sign-in, an empty one is none.
_SIGN_IN_KEYS = frozenset({"oauth_task_id"})
# Row fields compared as they are; ``actions`` and ``config`` have their own diff.
_PLAIN_FIELDS = ("display_name", "custom_name", "description", "status", "connection_id")


def tool_detail(before: Mapping[str, Any], after: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """The detail every tool event carries: which tool, of what type, whose.

    Args:
        before: The tool row (as stored before the write, or as created).
        after: The fields the write stores, when it renames the tool.

    Returns:
        ``tool_id``, ``tool_type``, ``tool_name``, ``owner_id`` and ``team_id``
        (``None`` values are dropped when the event is written).
    """
    merged = {**before, **(after or {})}
    owner_id = str(before.get("user_id") or "") or None
    return {
        "tool_id": str(before.get("id") or "") or None,
        "tool_type": before.get("name"),
        "tool_name": merged.get("display_name") or merged.get("custom_name") or before.get("name"),
        "owner_id": owner_id,
        "team_id": team_of_principal(owner_id),
    }


def _plain(value: Any) -> Any:
    return str(value) if isinstance(value, uuid.UUID) else value


def _has_value(value: Any) -> bool:
    return value not in (None, "", {}, [])


def _without_permission(action: Any) -> Any:
    if not isinstance(action, dict):
        return action
    return {key: value for key, value in action.items() if key not in _PERMISSION_FLAGS and key != "name"}


def changed_action_names(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """Names of the actions a write added, dropped or changed, a permission change aside.

    Args:
        before: The tool row as stored before the write.
        after: The tool row as the write leaves it (``before`` merged with the written fields).

    Returns:
        Sorted action names.
    """
    old = {a["name"]: _without_permission(a) for a in tool_actions(dict(before)) if isinstance(a.get("name"), str)}
    new = {a["name"]: _without_permission(a) for a in tool_actions(dict(after)) if isinstance(a.get("name"), str)}
    return sorted(name for name in old.keys() | new.keys() if old.get(name) != new.get(name))


def changed_config_fields(
    before: Optional[Mapping[str, Any]],
    after: Optional[Mapping[str, Any]],
    submitted: Optional[Mapping[str, Any]] = None,
) -> list[str]:
    """Names of the top-level config fields a write changed; never a value.

    A secret is sealed away by the write, so its stored form can't be compared:
    one the request carried a value for is named as changed (an api_tool
    header or query secret by its path, ``actions.<action>.<section>.<param>``).

    Args:
        before: The config as stored before the write.
        after: The config the write stores.
        submitted: The config the request sent, before secrets were sealed.

    Returns:
        Sorted field names.
    """
    before, after = dict(before or {}), dict(after or {})
    names = set()
    for key in before.keys() | after.keys():
        if key in _UNCOMPARED_CONFIG_KEYS:
            continue
        old, new = before.get(key), after.get(key)
        if key in _SIGN_IN_KEYS and not _has_value(new):
            # A re-save without signing in again sends it empty; the sign-in stands.
            continue
        if key == "actions" and isinstance(old, dict) and isinstance(new, dict):
            old = {name: _without_permission(action) for name, action in old.items()}
            new = {name: _without_permission(action) for name, action in new.items()}
        if old != new:
            names.add(key)
    for key, value in (submitted or {}).items():
        if key not in after and key not in _UNCOMPARED_CONFIG_KEYS and _has_value(value):
            names.add(key)
    names.update(_entered_action_secrets((submitted or {}).get("actions")))
    return sorted(str(name) for name in names)


def _entered_action_secrets(actions: Any) -> list[str]:
    """Paths of the api_tool header and query secrets a request entered a value for.

    The save blanks each one and seals its value away, so the stored config
    reads the same whether a key was kept or replaced: a value sent is a new one.

    Args:
        actions: The ``actions`` of the config the request sent.

    Returns:
        ``actions.<action>.<section>.<param>`` for each, never the value.
    """
    if not isinstance(actions, dict):
        return []
    paths = []
    for name, action in actions.items():
        if not isinstance(action, dict):
            continue
        for section in API_TOOL_SECRET_SECTIONS:
            block = action.get(section)
            props = block.get("properties") if isinstance(block, dict) else None
            if not isinstance(props, dict):
                continue
            paths.extend(
                f"actions.{name}.{section}.{param}" for param, spec in props.items()
                if isinstance(spec, dict) and _has_value(spec.get("value"))
            )
    return paths


def changed_tool_fields(
    before: Mapping[str, Any],
    written: Mapping[str, Any],
    submitted_config: Optional[Mapping[str, Any]] = None,
) -> tuple[list[str], list[str]]:
    """The row fields a write changed, and the config field names among them.

    Args:
        before: The tool row as stored before the write (its stored actions filled in).
        written: The fields the write stores.
        submitted_config: The config the request sent, when it sent one.

    Returns:
        ``(fields, config_fields)``, each sorted; both empty when nothing but
        a permission changed.
    """
    fields = {key for key in _PLAIN_FIELDS if key in written and _plain(written[key]) != _plain(before.get(key))}
    merged = {**before, **written}
    if changed_action_names(before, merged):
        fields.add("actions")
    config_fields: list[str] = []
    if "config" in written:
        config_fields = changed_config_fields(before.get("config"), written["config"], submitted_config)
        if config_fields:
            fields.add("config")
    return sorted(fields), config_fields


def record_tool_event(
    conn: Connection,
    event: str,
    *,
    actor: Optional[str],
    tool: Mapping[str, Any],
    after: Optional[Mapping[str, Any]] = None,
    **extra: Any,
) -> None:
    """Record one tool event with the tool's identity.

    Args:
        conn: Open connection inside the write's transaction.
        event: One of the ``TOOL_*`` names.
        actor: Who made the change.
        tool: The tool row.
        after: The fields the write stores, when it renames the tool.
        **extra: Field names, action names or the switch's new state; never a config value.
    """
    record_event(conn, event, actor=actor, **tool_detail(tool, after), **extra)


def record_tool_update(
    conn: Connection,
    *,
    actor: Optional[str],
    before: Mapping[str, Any],
    written: Mapping[str, Any],
    submitted_config: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Record ``tool.updated`` with the changed field names, when the write changed any.

    Args:
        conn: Open connection inside the write's transaction.
        actor: Who made the change.
        before: The tool row as stored before the write (its stored actions filled in).
        written: The fields the write stores.
        submitted_config: The config the request sent, when it sent one.

    Returns:
        Whether an event was recorded.
    """
    fields, config_fields = changed_tool_fields(before, written, submitted_config)
    if not fields:
        return False
    record_tool_event(conn, TOOL_UPDATED, actor=actor, tool=before, after=written, fields=fields,
                      config_fields=config_fields or None)
    return True

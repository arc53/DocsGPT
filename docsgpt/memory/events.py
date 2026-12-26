"""Tell a user's open tabs that an automatic memory update moved on."""

from __future__ import annotations

import logging
from typing import Any, Dict

from docsgpt.events.publisher import publish_user_event

logger = logging.getLogger(__name__)

MEMORY_UPDATED = "memory.updated"


def publish_update(row: Dict[str, Any]) -> None:
    """Publish an update's state; Activity reads the rest from the row. Never raises.

    Args:
        row: The ``memory_updates`` row after the change.
    """
    conversation_id = row.get("conversation_id")
    payload = {
        "update_id": str(row["id"]),
        "agent_id": str(row["agent_id"]),
        "conversation_id": str(conversation_id) if conversation_id else None,
        "trigger": row.get("trigger"),
        "status": row.get("status"),
        "changes": [{"path": c["path"], "action": c["action"]} for c in row.get("changes") or []],
        "error": row.get("error"),
    }
    scope = {"kind": "conversation", "id": str(conversation_id)} if conversation_id else {"kind": "memory"}
    try:
        publish_user_event(str(row["user_id"]), MEMORY_UPDATED, payload, scope=scope)
    except Exception:
        logger.exception("publishing memory update %s failed", row.get("id"))

"""Durable queue owned by a native chat message.

The message row lock serializes acceptance, claiming, closure and replacement.
The journal owns the final outcome. Until it commits, the original instruction
stays on the message, even after a checkpoint has claimed it.
"""

from __future__ import annotations

import json
from uuid import uuid4

from sqlalchemy import Connection, text

from docsgpt.activity.steering import (
    MAX_PENDING_INSTRUCTIONS,
    STEERING_CLOSED,
    STEERING_FULL,
    STEERING_QUEUED,
    SteeringEntry,
)
from docsgpt.utils import strip_null_bytes


class SteeringSettlementConflict(Exception):
    """The instruction was already settled by a previous transaction."""


class SteeringRepository:
    """Read and write a single message's durable steering queue."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def lock(self, message_id: str) -> dict | None:
        """Load steering state and hold the message lock until commit."""
        return self._conn.execute(
            text("SELECT steering_state FROM conversation_messages WHERE id = CAST(:mid AS uuid) FOR UPDATE"),
            {"mid": message_id},
        ).scalar_one_or_none()

    def _save(self, message_id: str, state: dict) -> None:
        self._conn.execute(
            text("UPDATE conversation_messages SET steering_state = CAST(:state AS jsonb) WHERE id = CAST(:mid AS uuid)"),
            {"mid": message_id, "state": json.dumps(state)},
        )

    def accept(self, message_id: str, state: dict | None, instruction: str, steering_id: str | None) -> str:
        """Append once to an owned message already locked by the caller."""
        if state is None or not state["open"]:
            return STEERING_CLOSED
        entries = state["entries"]
        if steering_id is not None and any(entry["id"] == steering_id for entry in entries):
            return STEERING_QUEUED
        if sum(entry["status"] == "pending" for entry in entries) >= MAX_PENDING_INSTRUCTIONS:
            return STEERING_FULL
        entries.append({
            "id": steering_id or uuid4().hex,
            "text": strip_null_bytes(instruction),
            "status": "pending",
        })
        self._save(message_id, state)
        return STEERING_QUEUED

    def claim(self, message_id: str) -> list[SteeringEntry]:
        """Reserve the next batch once, retaining it until its outcome commits."""
        state = self.lock(message_id)
        if state is None or not state["open"]:
            return []
        claimed = []
        for entry in state["entries"]:
            if entry["status"] == "pending":
                entry["status"] = "claimed"
                claimed.append(SteeringEntry(entry["text"], entry["id"]))
        if claimed:
            self._save(message_id, state)
        return claimed

    def close(self, message_id: str) -> list[SteeringEntry]:
        """Close acceptance and return entries that still need an outcome."""
        state = self.lock(message_id)
        if state is None:
            return []
        if state["open"]:
            state["open"] = False
            self._save(message_id, state)
        return [
            SteeringEntry(entry["text"], entry["id"])
            for entry in state["entries"] if entry["status"] in ("pending", "claimed")
        ]

    def settle(self, message_id: str, outcomes: list[dict]) -> None:
        """Mark a batch settled in the same transaction as its journal rows."""
        state = self.lock(message_id)
        if state is None:
            return
        by_id = {event.get("steering_id"): event for event in outcomes}
        if len(by_id) != len(outcomes):
            raise SteeringSettlementConflict(message_id)
        for entry in state["entries"]:
            if (event := by_id.get(entry["id"])) is not None:
                if entry["status"] == "settled":
                    raise SteeringSettlementConflict(message_id)
                entry["status"] = "settled"
                # Keep the original only when the SSE outcome withheld its text.
                if event.get("instruction"):
                    entry.pop("text", None)
                by_id.pop(entry["id"])
        if by_id:
            raise SteeringSettlementConflict(message_id)
        self._save(message_id, state)

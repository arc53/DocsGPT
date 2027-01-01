"""Put files into a new chat, stored by the backend's own code, for the specs in tests/e2e.

A tool of the chat stores the files it makes with ``persist_artifact``, but making one needs a sandbox, which the
e2e stack doesn't have. So this stores them and saves the turn that would have made them.

Reads ``{"user_id", "files": [{"name", "data", "tool"?}]}`` from stdin, ``data`` in base64. A name that comes again is
the next version of that file. Prints the id of the chat.
"""

from __future__ import annotations

import base64
import json
import sys

from docsgpt.sandbox.artifacts_capture import persist_artifact
from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.session import db_session

TOOL = "code_executor"


def store_files(user_id: str, files: list[dict], separate_turns: bool = False) -> str:
    """Store ``files`` in a new chat of ``user_id``, one tool call each.

    Args:
        user_id: The owner, the ``sub`` of their token.
        files: Each with its ``name``, its ``data`` in base64 and the ``tool`` that made it.
        separate_turns: Save each version in a reply with its own inline link.

    Returns:
        The chat's id.
    """
    with db_session() as conn:
        conversation_id = str(ConversationsRepository(conn).create(user_id, "Files")["id"])
    calls = []
    for number, file in enumerate(files):
        tool = file.get("tool", TOOL)
        stored = persist_artifact(
            file["name"],
            base64.b64decode(file["data"]),
            user_id=user_id,
            conversation_id=conversation_id,
            produced_by={"tool": tool},
        )
        if stored is None:
            raise RuntimeError(f"{file['name']} was not stored")
        artifact = {key: stored[key] for key in ("filename", "ref", "version")}
        calls.append(
            {
                "tool_name": tool,
                "call_id": f"call-{number}",
                "action_name": "run_code",
                "arguments": {},
                "result": "",
                "status": "completed",
                "artifact_id": stored["artifact_id"],
                "artifacts": [{"id": stored["artifact_id"], **artifact}],
            }
        )
    with db_session() as conn:
        conversations = ConversationsRepository(conn)
        for turn in ([[call] for call in calls] if separate_turns else [calls]):
            response = "Here they are."
            if separate_turns:
                item = turn[0]["artifacts"][0]
                response = f"[Read draft {item['version']}](artifact:{item['ref']})"
            message = {"prompt": "Make the files", "response": response, "tool_calls": turn}
            conversations.append_message(conversation_id, message)
    return conversation_id


if __name__ == "__main__":
    print(store_files(**json.load(sys.stdin)))

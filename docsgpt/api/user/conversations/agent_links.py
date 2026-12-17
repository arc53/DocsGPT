"""The public link of the agent behind a chat, as the conversation API shows it."""

from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, Optional

from sqlalchemy import text as sql_text
from sqlalchemy.engine import Connection

from docsgpt.api.user.resource_access import resolve
from docsgpt.storage.db.repositories.users import UsersRepository

logger = logging.getLogger(__name__)


def agent_link_tokens(
    conn: Connection, user_id: Optional[str], conversations: Iterable[Dict[str, Any]]
) -> Dict[str, str]:
    """The live public link token of each shared-usage chat's agent, where ``user_id`` may see it.

    A chat with someone else's agent opens on that agent's public page, so the
    client needs the agent's link token. It is read from the agent each time,
    never from the chat (a chat never stores it), so a replaced link shows its
    new token and a link turned off shows none. The token is an access detail
    of the agent: it is shown only to someone who opened the link (the record
    the chat itself is allowed by) or may manage the agent's access details,
    never to everyone who can chat with it.

    Args:
        conn: Open database connection.
        user_id: The person reading the chats.
        conversations: Conversation rows with ``id``, ``agent_id`` and
            ``is_shared_usage``.

    Returns:
        ``{conversation_id: token}`` for the chats whose agent link the reader
        may see; chats left out have none to show.
    """
    by_agent: Dict[str, list] = {}
    for conversation in conversations:
        agent_id = conversation.get("agent_id")
        if conversation.get("is_shared_usage") and agent_id:
            by_agent.setdefault(str(agent_id).lower(), []).append(str(conversation["id"]))
    if not user_id or not by_agent:
        return {}
    rows = conn.execute(
        sql_text(
            "SELECT id::text AS id, shared_token FROM agents "
            "WHERE id = ANY(CAST(:ids AS uuid[])) AND shared "
            "AND COALESCE(shared_token, '') <> ''"
        ),
        {"ids": list(by_agent)},
    ).fetchall()
    users = UsersRepository(conn)
    tokens: Dict[str, str] = {}
    for row in rows:
        agent_id = str(row._mapping["id"]).lower()
        if not _may_see_link(conn, users, user_id, agent_id):
            continue
        for conversation_id in by_agent.get(agent_id, ()):
            tokens[conversation_id] = row._mapping["shared_token"]
    return tokens


def _may_see_link(conn: Connection, users: UsersRepository, user_id: str, agent_id: str) -> bool:
    """Whether ``user_id`` opened the agent's link or may manage its access details.

    Args:
        conn: Open database connection.
        users: Users repository on ``conn``.
        user_id: The reader.
        agent_id: The agent.

    Returns:
        True when the reader may see the agent's link token; False when the
        access check fails, so a failure never shows it.
    """
    if users.has_shared(user_id, agent_id):
        return True
    try:
        access = resolve(conn, "agent", agent_id, user_id)
    except Exception:
        logger.warning("Agent access check failed for a chat's agent link", exc_info=True)
        return False
    return access is not None and access.can("manage_access_details")

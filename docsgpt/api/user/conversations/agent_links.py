"""The public link of the agent behind a chat, as the conversation API shows it."""

from __future__ import annotations

import hmac
import logging
from typing import Any, Dict, Iterable, List, Optional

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
    so a replaced link shows its new token and a link turned off shows none.
    The token is an access detail of the agent: it is shown only to someone
    who opened the link (the record the chat itself is allowed by) or may
    manage the agent's access details, never to everyone who can chat with it.

    Chats no longer store the token, but older ones may hold a copy. A copy
    still counts on the reader's own Personal chat while it equals the agent's
    current token and the reader has no other way to the agent, so a link
    user whose record is gone can reopen that chat on the link they used. It
    never reaches a team member or someone the agent is shared with, and a
    replaced link ends it.

    Args:
        conn: Open database connection.
        user_id: The person reading the chats.
        conversations: Conversation rows with ``id``, ``user_id``,
            ``agent_id``, ``is_shared_usage``, ``team_id`` and ``shared_token``.

    Returns:
        ``{conversation_id: token}`` for the chats whose agent link the reader
        may see; chats left out have none to show.
    """
    by_agent: Dict[str, List[Dict[str, Any]]] = {}
    for conversation in conversations:
        agent_id = conversation.get("agent_id")
        if conversation.get("is_shared_usage") and agent_id:
            by_agent.setdefault(str(agent_id).lower(), []).append(conversation)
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
        token = row._mapping["shared_token"]
        chats = by_agent.get(agent_id, ())
        sight = _link_sight(conn, users, user_id, agent_id)
        if sight == _SEES_LINK:
            shown = chats
        elif sight == _LINK_ONLY:
            shown = [chat for chat in chats if _holds_current_copy(chat, user_id, token)]
        else:
            continue
        for chat in shown:
            tokens[str(chat["id"])] = token
    return tokens


# How a reader stands towards an agent's link (see ``_link_sight``).
_SEES_LINK = "sees_link"
_LINK_ONLY = "link_only"
_NO_LINK = "no_link"


def _link_sight(conn: Connection, users: UsersRepository, user_id: str, agent_id: str) -> str:
    """How ``user_id`` stands towards the agent's link.

    Args:
        conn: Open database connection.
        users: Users repository on ``conn``.
        user_id: The reader.
        agent_id: The agent.

    Returns:
        ``_SEES_LINK`` when the reader opened the link or may manage the
        agent's access details; ``_LINK_ONLY`` when they have no access to the
        agent other than its link; ``_NO_LINK`` when they reach it some other
        way without seeing the link, or the access check fails, so a failure
        never shows it.
    """
    if users.has_shared(user_id, agent_id):
        return _SEES_LINK
    try:
        access = resolve(conn, "agent", agent_id, user_id)
    except Exception:
        logger.warning("Agent access check failed for a chat's agent link", exc_info=True)
        return _NO_LINK
    if access is None:
        return _LINK_ONLY
    return _SEES_LINK if access.can("manage_access_details") else _NO_LINK


def _holds_current_copy(chat: Dict[str, Any], user_id: str, token: str) -> bool:
    """Whether ``chat`` is the reader's Personal chat and stores the agent's current token.

    Args:
        chat: The conversation row.
        user_id: The reader.
        token: The agent's current link token.

    Returns:
        True when the stored copy equals ``token``.
    """
    stored = chat.get("shared_token")
    return bool(
        stored
        and chat.get("user_id") == user_id
        and chat.get("team_id") is None
        and hmac.compare_digest(str(stored), str(token))
    )

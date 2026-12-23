"""The public link of the agent behind a chat, as the conversation API shows it."""

from __future__ import annotations

import hmac
import logging
from typing import Any, Dict, Iterable, List, Optional, Set

from sqlalchemy import text as sql_text
from sqlalchemy.engine import Connection

from docsgpt.api.user.resource_access import resolve
from docsgpt.storage.db.repositories.users import UsersRepository

logger = logging.getLogger(__name__)


def agent_link_tokens(
    conn: Connection,
    user_id: Optional[str],
    conversations: Iterable[Dict[str, Any]],
    readable_agents: Optional[Set[str]] = None,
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
        readable_agents: The agents the request's credential may read, or None
            for every agent. A personal access token that may read
            conversations but not those agents gets no link for them: the
            link is an agent access detail (see
            :func:`~docsgpt.api.pat.rules.used_by_agent_allowlist`).

    Returns:
        ``{conversation_id: token}`` for the chats whose agent link the reader
        may see; chats left out have none to show.
    """
    readable = {str(agent_id).lower() for agent_id in readable_agents} if readable_agents is not None else None
    by_agent: Dict[str, List[Dict[str, Any]]] = {}
    for conversation in conversations:
        agent_id = conversation.get("agent_id")
        if not conversation.get("is_shared_usage") or not agent_id:
            continue
        agent_id = str(agent_id).lower()
        if readable is None or agent_id in readable:
            by_agent.setdefault(agent_id, []).append(conversation)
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
    if not rows:
        return {}
    opened = _opened_links(conn, user_id)
    tokens: Dict[str, str] = {}
    for row in rows:
        agent_id = str(row._mapping["id"]).lower()
        token = row._mapping["shared_token"]
        chats = by_agent.get(agent_id, ())
        sight = _SEES_LINK if agent_id in opened else _link_sight(conn, user_id, agent_id)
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


def _opened_links(conn: Connection, user_id: str) -> Set[str]:
    """The agents whose link ``user_id`` opened (``agent_preferences.shared_with_me``), read once.

    Args:
        conn: Open database connection.
        user_id: The reader.

    Returns:
        Lowercased agent ids; empty when the reader has no user row.
    """
    user = UsersRepository(conn).get(user_id) or {}
    preferences = user.get("agent_preferences")
    shared = preferences.get("shared_with_me") if isinstance(preferences, dict) else None
    return {str(agent_id).lower() for agent_id in shared or ()}


def _link_sight(conn: Connection, user_id: str, agent_id: str) -> str:
    """How ``user_id``, who has not opened the agent's link, stands towards it.

    Args:
        conn: Open database connection.
        user_id: The reader.
        agent_id: The agent.

    Returns:
        ``_SEES_LINK`` when the reader may manage the agent's access details;
        ``_LINK_ONLY`` when they have no access to the agent other than its
        link; ``_NO_LINK`` when they reach it some other way without seeing
        the link, or the access check fails, so a failure never shows it.
    """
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

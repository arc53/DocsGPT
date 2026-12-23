"""What a share link's reader sees of the shared chat.

The public page and the history a promptable link's questions run on are built
here from the same projection, so the model is never given more of the owner's
chat than the page shows.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set

from sqlalchemy import Connection, text

from docsgpt.api.answer.services.compression.types import is_compression_summary_row
from docsgpt.person_requests.chat import is_request_event, outside_card
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.attachments import AttachmentsRepository
from docsgpt.storage.db.repositories.conversations import ConversationsRepository


def _shared_tool_calls(tool_calls: Any) -> list:
    """A message's tool calls as a share shows them: without MCP App views, which a viewer can't open."""
    if not isinstance(tool_calls, list):
        return []
    return [
        {key: value for key, value in call.items() if key != "ui"} if isinstance(call, dict) else call
        for call in tool_calls
    ]


def _shared_person_request(metadata: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """``{"person_request": {status, title, deadline}}`` for a turn that stopped to ask a person, else ``{}``.

    A share's reader is an outside caller: it learns that the run waits (or
    no longer does), never who was asked, the message, the answer or the
    request's id (CONTRACT §11.6).

    Args:
        metadata: The message's ``message_metadata``.

    Returns:
        The keys to merge into the shared query.
    """
    card = outside_card(metadata.get("person_request")) if isinstance(metadata, dict) else None
    return {"person_request": card} if card is not None else {}


def _shared_wake(metadata: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """``{"wake": {source, count}}`` for a continuation turn, else ``{}``.

    A woken turn's prompt is the background event, not something the user
    wrote; the share says so, without the internal ids (``ref_id``,
    ``dedupe_key``) the owner's metadata keeps.

    Args:
        metadata: The message's ``message_metadata``.

    Returns:
        The keys to merge into the shared query.
    """
    if not isinstance(metadata, dict):
        return {}
    wake = metadata.get("wake")
    if not isinstance(wake, dict) and metadata.get("continuation") is not True:
        return {}
    source = wake.get("source") if isinstance(wake, dict) else None
    wakes = metadata.get("wakes")
    count = len(wakes) if isinstance(wakes, list) and wakes else 1
    shared: Dict[str, Any] = {"source": str(source) if source else "event", "count": count}
    # What a person reads about each event (label, status, detail); never the model's prompt. A request's
    # detail is its answer and who gave it, which a share's reader never learns (CONTRACT §11.6).
    entries = wakes if isinstance(wakes, list) and wakes else [wake] if isinstance(wake, dict) else []
    events = [
        {
            key: entry[key]
            for key in ("label", "status", "detail")
            if isinstance(entry.get(key), str)
            and entry[key]
            and not (key == "detail" and is_request_event(entry, source))
        }
        for entry in entries
        if isinstance(entry, dict)
    ]
    if any(events):
        shared["events"] = events
    return {"wake": shared}


def link_conversation(conn: Connection, link: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The conversation a share link shows, or None when it is gone.

    Args:
        conn: Open connection.
        link: The ``shared_conversations`` row.

    Returns:
        The conversation row.
    """
    conversation_id = link.get("conversation_id")
    if not conversation_id:
        return None
    owner = link.get("user_id")
    conversation = ConversationsRepository(conn).get_owned(str(conversation_id), owner) if owner else None
    if conversation is not None:
        return conversation
    # Fall back to any-user lookup in case the link's user_id is missing or
    # no longer the chat's owner; still keyed by the conversation's UUID.
    row = conn.execute(
        text("SELECT * FROM conversations WHERE id = CAST(:id AS uuid)"), {"id": str(conversation_id)}
    ).fetchone()
    return dict(row._mapping) if row is not None else None


def snapshot_messages(messages: List[Dict[str, Any]], first_n: Optional[int]) -> List[Dict[str, Any]]:
    """The stored messages a link covers: those that existed when it was made.

    ``first_n_queries`` counts stored rows, so the list is cut before the
    compression summaries earlier versions stored are dropped.

    Args:
        messages: The conversation's messages, oldest first.
        first_n: The link's ``first_n_queries``.

    Returns:
        The covered messages, oldest first.
    """
    return [msg for msg in messages[: first_n or 0] if not is_compression_summary_row(msg)]


def public_turn(msg: Dict[str, Any]) -> Dict[str, Any]:
    """A stored message as a share shows it (its attachments are the caller's to add).

    Args:
        msg: The message row.

    Returns:
        The shared query.
    """
    metadata = msg.get("metadata")
    wake = _shared_wake(metadata)
    timestamp = msg.get("timestamp")
    return {
        # A woken turn's prompt is the event text written for the model; the share shows the event.
        "prompt": "" if wake else msg.get("prompt"),
        "response": msg.get("response"),
        "thought": msg.get("thought"),
        "sources": msg.get("sources") or [],
        "tool_calls": _shared_tool_calls(msg.get("tool_calls")),
        # Only the order, not the rest of the private metadata.
        "segments": (metadata or {}).get("segments"),
        # What woke the agent, so the prompt reads as an event row.
        **wake,
        # A turn that waits for a person: only that it waits.
        **_shared_person_request(metadata),
        "timestamp": timestamp.isoformat() if hasattr(timestamp, "isoformat") else timestamp,
        "feedback": msg.get("feedback"),
    }


def snapshot_history(conn: Connection, link: Dict[str, Any]) -> List[Dict[str, Any]]:
    """A link's snapshot as chat history for the model: public prompts, answers and tool calls.

    Args:
        conn: Open connection.
        link: The ``shared_conversations`` row.

    Returns:
        History entries, oldest first.
    """
    messages = ConversationsRepository(conn).get_messages(str(link["conversation_id"]))
    history: List[Dict[str, Any]] = []
    for msg in snapshot_messages(messages, link.get("first_n_queries")):
        turn = public_turn(msg)
        entry: Dict[str, Any] = {"prompt": turn["prompt"] or "", "response": turn["response"] or ""}
        tool_calls = [call for call in turn["tool_calls"] if isinstance(call, dict)]
        if tool_calls:
            entry["tool_calls"] = tool_calls
        history.append(entry)
    return history


def key_backs_promptable_link(conn: Connection, api_key: str) -> bool:
    """Whether a promptable link hands ``api_key`` to everyone who opens it.

    Args:
        conn: Open connection.
        api_key: An agent's key.

    Returns:
        True while at least one promptable link carries the key.
    """
    return (
        conn.execute(
            # ``agents.key`` matches in any letter case, so a key sent in another case is the same key.
            text("SELECT 1 FROM shared_conversations WHERE lower(api_key) = lower(:key) AND is_promptable LIMIT 1"),
            {"key": api_key},
        ).fetchone()
        is not None
    )


def may_be_link_visit(conn: Connection, conversation: Dict[str, Any]) -> bool:
    """Whether a stored chat can be a visit to a promptable share link.

    Nothing stored says so: a visit is a hidden chat with the agent whose key
    the link carries, as that key's other chats are.

    Args:
        conn: Open connection.
        conversation: The chat's row (``agent_id``, ``api_key``, ``visibility``).

    Returns:
        False for a chat that surely isn't one.
    """
    if conversation.get("visibility") != "hidden":
        return False
    # The key the visit started with can have been replaced since, on the link too.
    agent = AgentsRepository(conn).get_by_id(str(conversation.get("agent_id") or ""))
    keys = {conversation.get("api_key"), (agent or {}).get("key")} - {None, ""}
    return any(key_backs_promptable_link(conn, key) for key in keys)


def key_may_use_conversation(
    conn: Connection, conversation: Optional[Dict[str, Any]], api_key: Optional[str], agent_id: Optional[Any]
) -> bool:
    """Whether a request made with an agent's key may act on a chat: continue it, read its files.

    Rating a chat by key also needs a chat that very key started (``SubmitFeedback``).

    A key acts as the agent's owner, who can read all of their own chats, so
    the chat has to be this agent's. It also has to be hidden, as a key's
    chats are, while the key belongs to a promptable share link: everyone who
    opens the link gets that key, and could name a chat from the owner's
    sidebar. Other keys may use a listed chat, since the API lets a client
    list the chats it starts (``visibility: "listed"``) and nothing stored
    tells those from the owner's.

    Args:
        conn: Open connection.
        conversation: The chat's row (``agent_id``, ``api_key``, ``visibility``), or None.
        api_key: The key the request came with.
        agent_id: The key's agent.

    Returns:
        False also for a chat that doesn't exist: the caller answers both the same way.
    """
    if not conversation or not api_key:
        return False
    same_agent = (conversation.get("api_key") or "").lower() == api_key.lower() or (
        bool(agent_id) and str(conversation.get("agent_id") or "") == str(agent_id)
    )
    return same_agent and (
        conversation.get("visibility") == "hidden" or not key_backs_promptable_link(conn, api_key)
    )


def files_key_may_not_read(
    conn: Connection, rows: List[Dict[str, Any]], api_key: str, agent_id: Optional[Any]
) -> Set[str]:
    """Which of the owner's attachments a request made with an agent's key must not open.

    Attachments don't record who uploaded them, only the messages they were
    sent with do. While a promptable link hands the key out, a file is refused
    once any message outside this agent's hidden chats carries it; a file no
    message carries is taken for this turn's upload. A zip and the files
    unpacked from it are refused together, whichever of them was sent and
    whichever ``rows`` holds: the zip's bytes contain every one of them.

    Args:
        conn: Open connection.
        rows: Attachment rows (``id``, ``metadata``), a zip's members included.
        api_key: The key the request came with.
        agent_id: The key's agent.

    Returns:
        The ids (``attachments.id``) of the refused rows.
    """
    if not rows or not key_backs_promptable_link(conn, api_key):
        return set()
    repo = AttachmentsRepository(conn)
    sent_as = repo.archive_families(rows)
    elsewhere = repo.sent_outside_agents_hidden_chats(sorted(set().union(*sent_as.values())), api_key, agent_id)
    return {row_id for row_id, ids in sent_as.items() if ids & elsewhere}

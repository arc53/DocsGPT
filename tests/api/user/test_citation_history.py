"""A saved citation keeps its labels, position, excerpt and link when the source setting changes."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager, nullcontext
from unittest.mock import patch

import pytest
from flask import Flask, request
from sqlalchemy import Connection

from docsgpt.agents.tools.graph_search import citation_doc
from docsgpt.api.answer.services.continuation_service import retire_paused_message
from docsgpt.api.user.analytics import routes as analytics
from docsgpt.api.user.conversations import routes as conversations
from docsgpt.api.user.sharing import routes as sharing
from docsgpt.connectors import attribution
from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.repositories.message_events import MessageEventsRepository
from docsgpt.storage.db.repositories.pending_tool_state import PendingToolStateRepository
from docsgpt.storage.db.repositories.shared_conversations import SharedConversationsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.user_logs import UserLogsRepository
from docsgpt.streaming import async_event_replay, event_replay

pytestmark = pytest.mark.unit
OWNER = "reader"
PAGE = {
    "text": "Install the CLI.",
    "metadata": {
        "title": "Setup / Installation",
        "path": "guide/install.md",
        "source": "HTTPS://docs.example.com/Install",
        "doc_id": "1b4e28ba-2fa1-51d2-883f-0016d3cca427",
    },
}


@pytest.fixture(params=[True, False], ids=["on-to-off", "off-to-on"])
def citations(request: pytest.FixtureRequest, pg_conn: Connection, monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Generate a citation with the real source setting alongside legacy citations."""
    for module in (attribution, conversations, sharing, analytics, event_replay):
        monkeypatch.setattr(module, "db_readonly", lambda: nullcontext(pg_conn))
    source = SourcesRepository(pg_conn).create(
        "Guide", user_id=OWNER, type="website", config={"retrieval": {"show_links": request.param}},
    )
    [page] = attribution.client_sources([citation_doc(str(source["id"]), PAGE)])
    assert ("url" in page) is request.param
    legacy = {"title": "Older guide", "text": "Before installing..."}
    older_page = {
        "source_id": f"docsgpt/indexes/{source['id']}/",
        "source": "HTTP://example.com/old" if request.param else "old.md",
        "title": "HTTP://example.com/old",
        "text": "The earlier release.",
    }
    if request.param:
        legacy["link"] = "https://legacy.example.com/old"
    return [page, legacy, older_page]


@contextmanager
def _after_switch(conn: Connection, citations: list[dict]) -> Iterator[None]:
    """Flip the setting, prove a new hit changes and check that readers never load today's sources."""
    source_id = citations[0]["source_id"]
    enabled = "url" not in citations[0]
    SourcesRepository(conn).update(source_id, OWNER, {"config": {"retrieval": {"show_links": enabled}}})
    assert ("url" in citation_doc(source_id, PAGE)) is enabled
    with patch.object(conn, "execute", wraps=conn.execute) as execute:
        yield
    for call in execute.call_args_list:
        assert not re.search(r"\b(?:from|join)\s+sources\b", str(call.args[0]), re.I)


def _tail(app: Flask, message_id: str) -> dict:
    """Read one message in the same way as a reconnecting client."""
    with app.test_request_context(f"/api/messages/{message_id}/tail"):
        request.decoded_token = {"sub": OWNER}
        response = conversations.GetMessageTail().get(message_id)
    assert response.status_code == 200
    return response.json


def test_saved_answer_in_history_public_share_tail_and_logs(
    flask_app: Flask, pg_conn: Connection, citations: list[dict],
) -> None:
    """All four readers return the stored citations in order without modifying the message."""
    chats = ConversationsRepository(pg_conn)
    chat = str(chats.create(OWNER, "Install")["id"])
    answer = "Follow the guide [1] and prerequisites [2]."
    message = chats.append_message(chat, {"prompt": "How?", "response": answer, "sources": citations})
    link = SharedConversationsRepository(pg_conn).create(chat, OWNER, first_n_queries=1)
    UserLogsRepository(pg_conn).insert(
        user_id=OWNER, endpoint="info",
        data={"action": "stream_answer", "question": "How?", "response": answer, "sources": citations},
    )

    with _after_switch(pg_conn, citations):
        with flask_app.test_request_context("/api/get_single_conversation", query_string={"id": chat}):
            request.decoded_token = {"sub": OWNER}
            [history] = conversations.GetSingleConversation().get().json["queries"]
        with flask_app.test_request_context(f"/api/shared_conversation/{link['uuid']}"):
            [shared] = sharing.GetPubliclySharedConversations().get(str(link["uuid"])).json["queries"]
        with flask_app.test_request_context("/api/get_user_logs", method="POST", json={"event_type": "chat"}):
            request.decoded_token = {"sub": OWNER}
            [log] = analytics.GetUserLogs().post().json["logs"]
        for row in (history, shared, log, _tail(flask_app, str(message["id"])), chats.get_messages(chat)[0]):
            assert row["response"] == answer
            assert row["sources"] == citations


@pytest.fixture
def streaming(pg_conn: Connection) -> tuple[str, str]:
    """Reserve an unfinished answer for a journal or a pause."""
    chats = ConversationsRepository(pg_conn)
    chat = str(chats.create(OWNER, "Install")["id"])
    message = chats.reserve_message(
        chat, prompt="How?", placeholder_response=conversations.TERMINATED_RESPONSE_PLACEHOLDER, status="streaming",
    )
    return chat, str(message["id"])


@pytest.mark.asyncio
async def test_journal_tail_and_live_reconnect(
    flask_app: Flask, pg_conn: Connection, citations: list[dict], streaming: tuple[str, str],
) -> None:
    """Reconnect replays the source event from PostgreSQL, then forwards the next live event intact."""
    _, mid = streaming
    snapshot = {"type": "source", "source": citations}
    live = {"type": "source", "source": [*citations, {"title": "More", "text": "Step two."}]}
    events = MessageEventsRepository(pg_conn)
    events.record(mid, 1, "source", snapshot)

    async def subscribe(*, on_subscribe: Callable[[], Awaitable[None]], poll_timeout: float) -> AsyncIterator[str]:
        """Deliver the next event after the real snapshot has loaded."""
        await on_subscribe()
        yield event_replay.encode_pubsub_message(mid, 2, "source", live)
        yield event_replay.encode_pubsub_message(mid, 3, "end", {"type": "end"})

    with _after_switch(pg_conn, citations), patch.object(async_event_replay, "AsyncTopic") as topic:
        assert _tail(flask_app, mid)["sources"] == citations
        topic.return_value.subscribe = subscribe
        stream = async_event_replay.build_message_event_stream_async(mid, last_event_id=0, user_id=OWNER)
        frames = [json.loads(line.split("data: ", 1)[1]) async for line in stream if line.startswith("id:")]
        assert frames == [snapshot, live, {"type": "end"}]
        assert events.read_after(mid)[0]["payload"] == snapshot


def test_three_day_pause_keeps_its_sources_without_a_journal(
    flask_app: Flask, pg_conn: Connection, citations: list[dict], streaming: tuple[str, str],
) -> None:
    """Reopening, resuming and retiring a paused turn all use the original snapshot."""
    chat, mid = streaming
    pauses = PendingToolStateRepository(pg_conn)
    pauses.save_state(
        chat, OWNER, messages=[], tools_dict={}, tool_schemas=[], ttl_seconds=3 * 86400,
        pending_tool_calls=[{"call_id": "c1", "pause_type": "awaiting_approval"}],
        agent_config={
            "reserved_message_id": mid, "retrieved_docs": citations,
            "prior_turn": {"response": "Checking [1]."}, "prior_tool_calls": [],
        },
    )
    with _after_switch(pg_conn, citations), patch("docsgpt.monitors.secret_refs.exposed_values", return_value={}):
        assert _tail(flask_app, mid)["sources"] == citations
        claimed = pauses.claim_state(chat, OWNER, ["c1"])
        assert claimed["agent_config"]["retrieved_docs"] == citations
        assert _tail(flask_app, mid)["sources"] == citations
        claim = str(claimed["id"]), claimed["resumed_at"]
        assert pauses.accept_decisions(*claim, answers={}, approved=["c1"])
        accepted = pauses.take_accepted(*claim)
        assert retire_paused_message(pg_conn, accepted, "interrupted") == mid
        assert ConversationsRepository(pg_conn).get_messages(chat)[0]["sources"] == citations

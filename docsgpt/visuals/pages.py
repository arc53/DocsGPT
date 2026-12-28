"""The pages the model writes for ``show_visual``: checked, kept once, and told again as text later.

The page itself is only in its artifact row (``ArtifactsRepository.create_visual``).
A paused turn, a summary and every later turn get its title and what it says.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

from sqlalchemy import Connection

from docsgpt.core.run_budget import is_budget_exhausted
from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.utils import get_encoding
from docsgpt.visuals.text import (
    MAX_DEPTH,
    MAX_ELEMENTS,
    PageTooComplex,
    has_broken_table,
    text_markdown,
    visual_markdown,
    visual_text,
)

logger = logging.getLogger(__name__)

MAX_HTML_BYTES = 256 * 1024
MAX_TITLE_CHARS = 200

#: What a later turn reads of a visual that was shown.
_SHOWN_EARLIER = "Shown to the user, in your answer."
#: What the model reads right after its call. Without the second sentence small models write the page into the reply too.
SHOWN = f"{_SHOWN_EARLIER} Go on in words: no HTML, and don't repeat its table."
#: What a later turn reads of one that went with its answer: the reader retried or edited the question.
_GONE = "This visual is no longer shown to the user."
#: How much of the newest visual, and of each older one, a later turn is told (tokens).
NEWEST_TOKENS = 4_000
OLDER_TOKENS = 200

_STYLES = re.compile(r"""\{[^{}<]*\}|\bstyle\s*=\s*(?:"[^"]*"|'[^']*')""")
_TEXT_COLOUR_BEHIND = re.compile(r"(\bbackground(?:-color)?\s*:\s*var\(\s*)--muted-foreground\b")
_WHITE_TEXT = re.compile(
    r"(?<![-\w])color\s*:\s*(?:white|#fff|rgba?\(\s*255[,\s]+255|var\(\s*--(?:background|card|primary-foreground)\b)",
    re.IGNORECASE,
)
_PADDING = re.compile(r"\bpadding[-\w]*\s*:(?!\s*0(?:px)?\s*[;\"'}])")


class VisualRefused(Exception):
    """A visual that is not shown; the message tells the model why and what to do instead."""

    #: Set when the call is the model's business alone: the chat shows nothing of it.
    error_type: Optional[str] = None


class BelongsInReply(VisualRefused):
    """A Mermaid diagram: the app draws it in the reply, not here."""

    error_type = "mermaid_in_reply"


def _clean(value: Any) -> str:
    """The text as PostgreSQL can keep it: without NUL characters and halves of characters."""
    return value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8") if isinstance(value, str) else ""


def _with_readable_boxes(html: str) -> str:
    """The page with a light ground where a box has the dark colour of quiet text.

    Small models take ``--muted-foreground`` for a ground now and then, also when they are told what it is for. A
    style without padding is a line or a dot, and white text can be read on it, so both stay.
    """
    if _WHITE_TEXT.search(html):
        return html
    return _STYLES.sub(
        lambda style: _TEXT_COLOUR_BEHIND.sub(r"\1--muted", style[0]) if _PADDING.search(style[0]) else style[0], html
    )


def checked_page(arguments: Dict[str, Any]) -> Tuple[str, str, str]:
    """The title, the page and its visible text of a ``show_visual`` call.

    Args:
        arguments: The call's arguments.

    Raises:
        VisualRefused: A part is missing, the page is over a limit, a table in it would lose names or numbers, or
            it is a Mermaid diagram.
    """
    if _clean(arguments.get("mermaid")).strip():
        raise BelongsInReply(
            "Not shown yet: the app draws Mermaid only in your reply. Write this source there now, as a ```mermaid "
            "block, and don't call show_visual for it again."
        )
    title, html = " ".join(_clean(arguments.get("title")).split())[:MAX_TITLE_CHARS], _clean(arguments.get("html"))
    if not title:
        raise VisualRefused("Not shown: title is missing. Call show_visual again with a title and html.")
    if "<" not in html:
        raise VisualRefused(
            "Not shown: html is missing. Call show_visual again with the whole page in html, also when you showed "
            "it before."
        )
    size = len(html.encode("utf-8"))
    if size > MAX_HTML_BYTES:
        raise VisualRefused(
            f"Not shown: html has {size:,} bytes, and the limit is {MAX_HTML_BYTES:,}. Show less data, or answer "
            "with text and a Markdown table."
        )
    try:
        text, broken_table = visual_text(html), has_broken_table(html)
    except PageTooComplex:
        raise VisualRefused(
            f"Not shown: the page has more than {MAX_ELEMENTS:,} elements, or elements more than {MAX_DEPTH} deep "
            "inside each other. Make a simpler page and close its tags."
        ) from None
    if broken_table:
        raise VisualRefused(
            "Not shown: a table has text outside its cells, or a row with more cells than the first. Call show_visual "
            "again with a whole <table> and every row like <tr><td>name</td><td>number</td></tr>."
        )
    return title, _with_readable_boxes(html), text


def keep_page(user_id: str, conversation_id: Optional[str], message_id: Optional[str], title: str, html: str) -> str:
    """Keep a page with the answer that shows it; return its id.

    Args:
        user_id: Whose storage it counts in.
        conversation_id: The chat.
        message_id: The answer.
        title: The page's title.
        html: The page.

    Raises:
        VisualRefused: The storage is full, or the page can't be saved.
    """
    from docsgpt.sandbox.artifacts_capture import QuotaExceeded, enforce_user_quota

    visual_id = None
    try:
        if conversation_id and message_id:
            with db_session() as conn:
                repo = ArtifactsRepository(conn)
                enforce_user_quota(repo, user_id, len(html.encode("utf-8")), new_artifact=True)
                visual_id = repo.create_visual(
                    user_id, conversation_id=conversation_id, message_id=message_id, title=title, html=html
                )
    except QuotaExceeded:
        raise VisualRefused(
            "Not shown: the user's storage for files is full. Say so, and answer with text and a Markdown table."
        ) from None
    except Exception as exc:
        if is_budget_exhausted(exc):
            raise
        logger.exception("Could not keep a visual")
    if visual_id is None:
        raise VisualRefused("Not shown: it could not be saved. Answer with text and a Markdown table.")
    return visual_id


def _shown_before(text: str, max_tokens: int) -> str:
    """What a call's result says of its page once the page is no longer in the call."""
    encoding = get_encoding()
    tokens = encoding.encode_ordinary(text)
    if len(tokens) > max_tokens:
        text = encoding.decode(tokens[:max_tokens]).rstrip("\ufffd") + "\n(The rest is left out here.)"
    return f"{_SHOWN_EARLIER} It says:\n{text}" if text else _SHOWN_EARLIER


def with_visual_texts(history: List[Dict], conversation_id: Optional[str]) -> List[Dict]:
    """The chat's earlier turns, each visual's call with what the visual says, or that it is gone.

    Args:
        history: The turns, oldest first. Not changed; it is returned itself when it shows no visual.
        conversation_id: The chat; a visual of another one is not read.
    """
    calls = [
        call for turn in history if isinstance(turn, dict)
        for call in turn.get("tool_calls") or [] if isinstance(call, dict) and isinstance(call.get("visual"), dict)
    ]
    if not calls or not conversation_id:
        return history
    ids = [str(call["visual"].get("id")) for call in calls]
    try:
        with db_readonly() as conn:
            pages = ArtifactsRepository(conn).visual_pages(ids, conversation_id)
        said = {
            visual_id: _shown_before(visual_text(html), NEWEST_TOKENS if visual_id == ids[-1] else OLDER_TOKENS)
            for visual_id, html in pages.items()
        }
    except Exception as exc:
        if is_budget_exhausted(exc):
            raise
        logger.warning("Could not read what the chat's visuals say", exc_info=True)
        return history

    def told(call: Any) -> Any:
        visual = call.get("visual") if isinstance(call, dict) else None
        if not isinstance(visual, dict):
            return call
        text = said.get(str(visual.get("id")))
        if text is None and call.get("result") == SHOWN:
            text = _GONE
        return {**call, "result": text} if text else call

    return [
        {**turn, "tool_calls": [told(call) for call in turn["tool_calls"]]}
        if isinstance(turn, dict) and turn.get("tool_calls") else turn
        for turn in history
    ]


def answer_markdown(conn: Connection, message: Mapping[str, Any]) -> Optional[str]:
    """A saved answer with each of its visuals, as Markdown, where the answer shows it.

    A visual that says nothing in words, or is gone, is its title.

    Args:
        conn: Database connection.
        message: The answer's ``conversation_messages`` row.
    """
    shown = {
        call.get("call_id"): call["visual"]
        for call in message["tool_calls"] or [] if isinstance(call, dict) and isinstance(call.get("visual"), dict)
    }
    if not shown:
        return message["response"]
    pages = ArtifactsRepository(conn).visual_pages(
        [str(visual.get("id")) for visual in shown.values()], str(message["conversation_id"])
    )
    said = {
        call_id: visual_markdown(pages.get(str(visual.get("id")), ""), title) or text_markdown(title)
        for call_id, visual in shown.items() for title in [str(visual.get("title") or "")]
    }
    # The saved order has the length of each stretch of text as a browser counts it.
    rest = (message["response"] or "").encode("utf-16-le", "surrogatepass")
    order = (message["message_metadata"] or {}).get("segments") or []
    if sum(2 * item["length"] for item in order if item["kind"] == "text") != len(rest):
        order = []
    parts, text = [], b""
    for item in order:
        if item["kind"] == "text":
            text, rest = text + rest[:2 * item["length"]], rest[2 * item["length"]:]
        elif item.get("call_id") in said:
            parts += [text.decode("utf-16-le", "surrogatepass"), said.pop(item["call_id"])]
            text = b""
    parts = [*said.values(), *parts, (text + rest).decode("utf-16-le", "surrogatepass")]
    return "\n\n".join(part.strip() for part in parts if part.strip())


def without_pages(agent: Any, messages: List[Dict]) -> List[Dict]:
    """This turn's messages without the pages in its calls, for whatever outlives the turn.

    A shown page's result says what the page says instead.

    Args:
        agent: The agent whose turn it is; its executor knows the names the model called the tool by.
        messages: The model's messages. Not changed.
    """
    names = getattr(getattr(agent, "tool_executor", None), "page_calls", None)
    if not names:
        return messages
    said: Dict[Any, str] = {}
    cleaned: List[Dict] = []
    for message in messages:
        calls = message.get("tool_calls") or []
        if any(_name(call) in names for call in calls):
            calls = [_without_page(call, said) if _name(call) in names else call for call in calls]
            message = {**message, "tool_calls": calls}
        elif message.get("content") == SHOWN and message.get("tool_call_id") in said:
            message = {**message, "content": said.pop(message["tool_call_id"])}
        cleaned.append(message)
    return cleaned


def _name(call: Dict) -> Optional[str]:
    return (call.get("function") or {}).get("name")


def _without_page(call: Dict, said: Dict[Any, str]) -> Dict:
    """One call without its ``html``; what the page says goes in ``said`` under the call's id."""
    function = call["function"]
    try:
        arguments = json.loads(function.get("arguments") or "{}")
        said[call.get("id")] = _shown_before(visual_text(arguments.pop("html", "")), NEWEST_TOKENS)
    except PageTooComplex:
        pass  # The html is out already; what such a page says is not read.
    except Exception:
        # No object, or a page that was refused as it can't be read.
        arguments = {}
    return {**call, "function": {**function, "arguments": json.dumps(arguments)}}

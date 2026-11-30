"""When a source's sync stops being worth running, and what its owner is told.

A sync that fails the same way every time (the selection is over a size cap,
nothing in it can be read) costs a full download on every schedule and never
gets anywhere. This module decides, from a failed sync's error and the
source's record of failures, when to pause the schedule
(``sources.metadata.sync_paused``), when a pause no longer holds, and the
words of the notices a source's owner gets. It holds no state and does no
I/O but :func:`clear_failure_pause`: the worker and the sync routes read and
write the metadata.

``metadata.sync_failures = {count, reason, last_at}`` counts a source's
consecutive failed syncs; a sync that succeeds removes it.

``metadata.sync_paused = {reason, since, ...}`` pauses the schedule. The key
is shared with the pauses for want of a payer (``sync_no_payer``); the ones
written here have a reason in :data:`FAILURE_PAUSE_REASONS`:

* a size cap (``too_many_files``, ``too_many_tokens``, ``too_big_estimated``,
  ``nothing_fits``), on the first such failure: it would fail again;
* ``ocr_refused``: every file needs OCR, which may not run (no allowance, no
  payer), on the first such failure;
* ``repeated_failures``: any other error, ``SYNC_PAUSE_AFTER_FAILURES``
  syncs in a row.

A paused source keeps serving its last index. The pause is lifted when a
person asks for a sync, when the selection changes, when the cap it is over
goes up, or (for ``ocr_refused``) when OCR may run again; and by any sync
that succeeds.

A source's owner is told once per state change, never per sync: when its
sync pauses, when it first becomes partly indexed (the token limit), and
when OCR is first skipped in a quota period. :func:`on_source_notice` lets a
deployment add a channel of its own (an email).
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional

from docsgpt.parser.file.base_parser import OcrRefusedError
from docsgpt.parser.ingest_limits import (
    NOTHING_FITS,
    TOO_BIG_ESTIMATED,
    TOO_MANY_FILES,
    TOO_MANY_TOKENS,
    IngestTooLarge,
    compact_count,
)

logger = logging.getLogger(__name__)

#: ``sources.metadata`` keys.
PAUSED_KEY = "sync_paused"
FAILURES_KEY = "sync_failures"

#: Every file needs OCR, and OCR may not run.
OCR_REFUSED = "ocr_refused"
#: Several syncs in a row failed for a reason that might have passed.
REPEATED_FAILURES = "repeated_failures"
#: A failed sync's reason when its error names none.
ERROR = "error"

#: The caps a token limit decides, and the one a file limit does.
TOKEN_CAP_REASONS = (TOO_MANY_TOKENS, TOO_BIG_ESTIMATED, NOTHING_FITS)
#: The reasons of the pauses this module writes (others share the key).
FAILURE_PAUSE_REASONS = (TOO_MANY_FILES, *TOKEN_CAP_REASONS, OCR_REFUSED, REPEATED_FAILURES)

#: ``notify_user`` kinds (``docsgpt/notifications/kinds.py``).
NOTICE_PAUSED = "source_paused"
NOTICE_PARTIAL = "source_partial"
NOTICE_OCR_SKIPPED = "source_ocr_skipped"

#: Where a notice's Open goes.
SOURCES_URL = "/settings/knowledge"

#: Characters of an error kept in the metadata and shown in a notice.
_ERROR_CHARS = 200


def _now(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).isoformat()


@dataclass(frozen=True)
class SyncFailure:
    """A failed sync, as the pause rules read it.

    Attributes:
        reason: A cap's reason, ``ocr_refused``, or ``error``.
        deterministic: Whether the next sync would fail the same way.
        detail: The numbers that say why (``limit``, ``count``, ``tokens``,
            ``files``, ``bytes``, ``file``, ``ocr``), or the ``error`` text.
    """

    reason: str
    deterministic: bool
    detail: Dict[str, Any] = field(default_factory=dict)


def classify(error: BaseException) -> SyncFailure:
    """Read a failed sync's error.

    Args:
        error: What the sync raised.

    Returns:
        The failure. A size cap and an OCR refusal are deterministic: the
        next sync meets the same selection, limit and balance.
    """
    if isinstance(error, IngestTooLarge):
        detail: Dict[str, Any] = {"limit": int(error.limit), "count": int(error.count)}
        if error.estimate is not None:
            estimate = error.estimate.to_dict()
            detail.update({key: estimate[key] for key in ("tokens", "files", "bytes") if key in estimate})
        if error.file:
            detail["file"] = error.file
        return SyncFailure(error.reason, True, detail)
    if isinstance(error, OcrRefusedError):
        return SyncFailure(OCR_REFUSED, True, {"ocr": error.reason})
    return SyncFailure(ERROR, False, {"error": str(error)[:_ERROR_CHARS]})


def failures_after(stored: Any, failure: SyncFailure, now: Optional[datetime] = None) -> Dict[str, Any]:
    """A source's ``sync_failures`` after one more failed sync.

    Args:
        stored: ``metadata.sync_failures`` as stored.
        failure: The sync that just failed.
        now: When; the current time by default.

    Returns:
        ``{count, reason, last_at}``: the consecutive failures so far, and the last one's reason.
    """
    count = 0
    if isinstance(stored, Mapping):
        try:
            count = max(0, int(stored.get("count") or 0))
        except (TypeError, ValueError):
            count = 0
    return {"count": count + 1, "reason": failure.reason, "last_at": _now(now)}


def selection_key(remote_data: Any) -> str:
    """A short hash of what a source syncs (its ``remote_data``), to tell when the selection changed.

    Args:
        remote_data: The stored selection, a dict or its JSON.
    """
    if isinstance(remote_data, str):
        try:
            remote_data = json.loads(remote_data)
        except ValueError:
            pass
    if isinstance(remote_data, dict):
        # Left by a sync, not chosen by anyone.
        remote_data = {
            key: value for key, value in remote_data.items()
            if key not in ("sync_fingerprint", "failed_files", "files_failed")
        }
    encoded = json.dumps(remote_data, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def pause_after(
    failure: SyncFailure,
    failures: Mapping[str, Any],
    *,
    threshold: int,
    remote_data: Any = None,
    now: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """The pause a failed sync earns its source, if any.

    Args:
        failure: The sync that just failed.
        failures: The source's ``sync_failures`` counting it (:func:`failures_after`).
        threshold: ``SYNC_PAUSE_AFTER_FAILURES``; ``0`` never pauses for
            failures that might pass.
        remote_data: The source's selection, so a change of it lifts the pause.
        now: When; the current time by default.

    Returns:
        ``metadata.sync_paused``, or None while the schedule should go on.
    """
    base = {"since": _now(now), "selection": selection_key(remote_data)}
    if failure.deterministic:
        return {"reason": failure.reason, **failure.detail, **base}
    count = int(failures.get("count") or 0)
    if threshold > 0 and count >= threshold:
        return {"reason": REPEATED_FAILURES, "count": count, **failure.detail, **base}
    return None


def is_failure_pause(pause: Any) -> bool:
    """Whether a stored ``sync_paused`` is one this module wrote (not a pause for want of a payer)."""
    return isinstance(pause, Mapping) and pause.get("reason") in FAILURE_PAUSE_REASONS


def pause_lifted(
    pause: Any,
    *,
    remote_data: Any = None,
    token_limit: int = 0,
    file_limit: int = 0,
    ocr_allowed: Optional[Callable[[], bool]] = None,
) -> bool:
    """Whether a failure pause no longer holds, without anyone asking for a sync.

    Args:
        pause: The stored ``sync_paused``.
        remote_data: The source's selection now.
        token_limit: Its owner's token limit now (``token_limit_for``); ``0`` is none.
        file_limit: ``INGEST_MAX_FILES`` now; ``0`` is none.
        ocr_allowed: Asked only for an ``ocr_refused`` pause: whether OCR may run for the source now.

    Returns:
        True when the selection changed, the cap the source was over went up
        (or is off), or OCR may run again. A pause for repeated failures is
        lifted only by a person. False for a pause that is not a failure pause.
    """
    if not is_failure_pause(pause):
        return False
    recorded = pause.get("selection")
    if recorded and recorded != selection_key(remote_data):
        return True
    reason = pause.get("reason")
    try:
        limit = int(pause.get("limit") or 0)
    except (TypeError, ValueError):
        limit = 0
    if reason in TOKEN_CAP_REASONS:
        return token_limit <= 0 or (limit > 0 and token_limit > limit)
    if reason == TOO_MANY_FILES:
        return file_limit <= 0 or (limit > 0 and file_limit > limit)
    if reason == OCR_REFUSED:
        try:
            return bool(ocr_allowed()) if ocr_allowed is not None else False
        except Exception:  # noqa: BLE001 - a failed check keeps the pause
            logger.warning("Could not check whether OCR may run again; the pause stays", exc_info=True)
            return False
    return False


#: What of a failure pause leaves the server.
_VIEW_KEYS = ("limit", "count", "tokens", "files", "bytes", "file", "ocr", "error")


def pause_view(pause: Any) -> Optional[Dict[str, Any]]:
    """A failure pause as the sources API returns it.

    Args:
        pause: The stored ``sync_paused``.

    Returns:
        ``{reason, since, detail}``, or None for anything but a failure pause.
    """
    if not is_failure_pause(pause):
        return None
    return {
        "reason": pause.get("reason"),
        "since": pause.get("since"),
        "detail": {key: pause[key] for key in _VIEW_KEYS if pause.get(key) is not None},
    }


def clear_failure_pause(conn: Any, source_id: str, owner: str) -> bool:
    """Lift a source's failure pause and forget its failures: a person asked for a sync.

    A pause for want of a payer (``sync_no_payer``) is left as it is.

    Args:
        conn: Open connection, in a transaction.
        source_id: The source.
        owner: Its owner.

    Returns:
        Whether a failure pause was lifted.
    """
    from docsgpt.storage.db.repositories.sources import SourcesRepository

    repo = SourcesRepository(conn)
    row = repo.get_for_update(str(source_id), owner)
    if row is None:
        return False
    metadata = row.get("metadata")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            metadata = {}
    metadata = metadata if isinstance(metadata, dict) else {}
    lifted = is_failure_pause(metadata.get(PAUSED_KEY))
    if lifted:
        repo.remove_metadata_key(str(row["id"]), owner, PAUSED_KEY)
    if FAILURES_KEY in metadata:
        repo.remove_metadata_key(str(row["id"]), owner, FAILURES_KEY)
    return lifted


# ---------------------------------------------------------------------------
# Notices
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceNotice:
    """One thing a source's owner is told.

    Attributes:
        kind: ``source_paused``, ``source_partial`` or ``source_ocr_skipped``.
        source_id: The source.
        owner: Its owner (a person, or a team's principal).
        name: Its name, which is the notice's title.
        body: What happened, the numbers, and what to do.
        detail: The state behind it (the pause, the limit state, the OCR state).
        actor_id: The person who started the sync, if any.
    """

    kind: str
    source_id: str
    owner: str
    name: str
    body: str
    detail: Dict[str, Any] = field(default_factory=dict)
    actor_id: Optional[str] = None


_notice_hooks: List[Callable[[SourceNotice], None]] = []


def on_source_notice(hook: Callable[[SourceNotice], None]) -> Callable[[SourceNotice], None]:
    """Register another channel for source notices (a deployment's email, say).

    The hook is called after the in-app notification, once per notice, with
    the :class:`SourceNotice`. What it raises is logged and goes no further.

    Args:
        hook: Called with each notice.

    Returns:
        The hook, so this works as a decorator.
    """
    _notice_hooks.append(hook)
    return hook


def send_notice(notice: SourceNotice) -> None:
    """Tell a source's owner: the in-app notification, then every registered hook. Never raises.

    Args:
        notice: What to say.
    """
    try:
        from docsgpt.notifications.notify import notify_user

        notify_user(
            user_id=notice.owner, conversation_id=None, kind=notice.kind, title=notice.name, body=notice.body,
            url=SOURCES_URL, actor_id=notice.actor_id,
        )
    except Exception:  # noqa: BLE001 - a notice never fails a sync
        logger.exception("Could not notify about source %s", notice.source_id)
    for hook in list(_notice_hooks):
        try:
            hook(notice)
        except Exception:  # noqa: BLE001 - one channel's failure is not another's
            logger.exception("A source notice hook failed for source %s", notice.source_id)


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def pause_text(pause: Mapping[str, Any]) -> str:
    """Why a source's sync is paused and what to do, in one or two sentences (English: a notice's body).

    Args:
        pause: The stored ``sync_paused`` (a failure pause).
    """
    reason = pause.get("reason")
    limit = _int(pause.get("limit"))
    again = "then press Sync now"
    if reason == TOO_MANY_FILES:
        return (
            f"Sync paused: it has more than {limit:,} files, the most one source can hold. "
            f"Pick a smaller folder or split it, {again}."
        )
    if reason == TOO_BIG_ESTIMATED:
        return (
            f"Sync paused: it is too big (about {compact_count(_int(pause.get('tokens')))} tokens, limit "
            f"{compact_count(limit)}). Pick a subfolder, split it or remove duplicates, {again}."
        )
    if reason == NOTHING_FITS:
        first = f' The first is "{pause["file"]}".' if pause.get("file") else ""
        return (
            f"Sync paused: every file has more than {compact_count(limit)} tokens of text on its own, the most "
            f"one source can hold.{first} Split the files or pick others, {again}."
        )
    if reason == TOO_MANY_TOKENS:
        return (
            f"Sync paused: it has more than {compact_count(limit)} tokens of text, the most one source can hold. "
            f"Split it into smaller sources, {again}."
        )
    if reason == OCR_REFUSED:
        if pause.get("ocr") == "no_payer":
            return "Sync paused: its files need OCR, and nobody can be billed for it."
        return (
            "Sync paused: its files need OCR, and your usage quota is used up. "
            "It resumes once the quota resets or is raised."
        )
    count = _int(pause.get("count"))
    error = str(pause.get("error") or "").strip()
    last = f" Last error: {error}" if error else ""
    return f"Sync paused after {count} failed syncs in a row.{last} Fix the cause, {again}."


def partial_text(state: Mapping[str, Any]) -> str:
    """What a partly indexed source's owner is told (``metadata.ingest_limit``).

    Args:
        state: The stored limit state.
    """
    return (
        f"Partly indexed: {_int(state.get('indexed_files')):,} of {_int(state.get('total_files')):,} files fit "
        f"under the limit of {compact_count(_int(state.get('limit')))} tokens. Split the folder into smaller "
        "sources, pick a subfolder or remove duplicates to index the rest."
    )


def ocr_skipped_text(state: Mapping[str, Any]) -> str:
    """What the owner of a source with files waiting for OCR is told (``metadata.ocr_skipped``).

    Args:
        state: The stored OCR state.
    """
    files = _int(state.get("files"))
    noun = "file" if files == 1 else "files"
    if state.get("reason") == "no_payer":
        return f"OCR was skipped on {files:,} {noun}: nobody can be billed for it. The rest is indexed."
    return (
        f"OCR was skipped on {files:,} {noun}: your usage quota is used up. The rest is indexed, and they are "
        "read again once the quota resets or is raised."
    )

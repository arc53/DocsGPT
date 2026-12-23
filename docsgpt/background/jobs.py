"""Job lifecycle: create a job at hand-off, and finish it once, from whichever runner gets there.

``finalize`` is the single exit: it writes the final row (once), settles the
``tool_call_attempts`` journal row the turn left ``proposed``, updates the
origin message's tool-call entry so a reload shows the outcome, publishes
``job.updated`` and hands the job to delivery.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Mapping, Optional, Tuple

from docsgpt.background import pool
from docsgpt.background.context import BackgroundContext
from docsgpt.background.events import publish_job_updated
from docsgpt.background.results import (
    LOST_NOTE,
    STORED_RESULT_MAX_CHARS,
    head_tail,
    job_notices,
    stored_result,
    tail_of,
)
from docsgpt.core.settings import settings
from docsgpt.storage.db.redaction import redact_secrets
from docsgpt.storage.db.repositories.background_jobs import BackgroundJobsRepository
from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.repositories.tool_call_attempts import ToolCallAttemptsRepository
from docsgpt.storage.db.session import db_readonly, db_session

logger = logging.getLogger(__name__)

#: Longest string argument kept on the job row; a long code body keeps its head.
_ARG_VALUE_MAX_CHARS = 8_000

#: Tools whose jobs are code runs (``kind = code_exec``).
_CODE_TOOLS = frozenset({"code_executor"})


def redact_args(arguments: Any) -> Dict[str, Any]:
    """The call's arguments as stored on the job: secrets redacted, long strings cut.

    Args:
        arguments: The model's arguments.

    Returns:
        A JSON-safe dict.
    """
    if not isinstance(arguments, dict):
        return {}

    def _bound(value: Any) -> Any:
        if isinstance(value, str) and len(value) > _ARG_VALUE_MAX_CHARS:
            return value[:_ARG_VALUE_MAX_CHARS] + f"...[{len(value) - _ARG_VALUE_MAX_CHARS} more characters]"
        if isinstance(value, dict):
            return {k: _bound(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_bound(v) for v in value]
        return value

    return _bound(redact_secrets(arguments))


def job_kind(tool_name: Optional[str]) -> str:
    """``code_exec`` for code runs, ``tool_call`` for everything else."""
    return "code_exec" if tool_name in _CODE_TOOLS else "tool_call"


def create_job(
    context: BackgroundContext,
    *,
    tool_name: str,
    action_name: str,
    journal_key: str,
    arguments: Any,
    runner: str = "inprocess",
    watch: Optional[dict] = None,
    external: Optional[dict] = None,
    output_tail: Optional[str] = None,
) -> Tuple[Dict[str, Any], bool]:
    """Write the job row for a call being handed off, before the turn hears its id.

    Args:
        context: The turn's background context.
        tool_name: The tool's name.
        action_name: The action called.
        journal_key: The call's turn-scoped key (``tool_call_attempts``).
        arguments: The model's arguments (redacted here).
        runner: Who finishes the job.
        watch: The call's ``watch`` spec.
        external: Runner handles.
        output_tail: Output seen so far.

    Returns:
        ``(row, created)``.
    """
    if context.continuation:
        # A woken turn's own job: its wake offers no fixed re-run, so a crashing script can't loop.
        external = {**(external or {}), "started_by_continuation": True}
    if context.model_id:
        # A poll-only or silent turn can leave no message to look up when the result is judged.
        external = {**(external or {}), "origin_model_id": context.model_id}
    with db_session() as conn:
        row, created = BackgroundJobsRepository(conn).create(
            user_id=context.user_id,
            conversation_id=context.conversation_id,
            origin_message_id=context.origin_message_id,
            tool_call_id=journal_key,
            agent_id=context.agent_id,
            tool_name=tool_name,
            action_name=action_name,
            kind=job_kind(tool_name),
            args=redact_args(arguments),
            runner=runner,
            # A celery job takes its lease when a worker starts it.
            lease_owner=pool.lease_owner() if runner == "inprocess" else None,
            auto_resume=context.auto_resume(),
            watch=watch,
            external=external,
            output_tail=tail_of(output_tail) if output_tail else None,
            max_seconds=int(settings.BACKGROUND_JOB_MAX_SECONDS),
        )
    if created:
        publish_job_updated(row)
    return row, created


def within_caps(context: BackgroundContext) -> bool:
    """Whether the conversation and the user may start another background job."""
    conversation_cap = int(settings.BACKGROUND_MAX_JOBS_PER_CONVERSATION)
    user_cap = int(settings.BACKGROUND_MAX_JOBS_PER_USER)
    if conversation_cap <= 0 or user_cap <= 0:
        return False
    with db_readonly() as conn:
        repo = BackgroundJobsRepository(conn)
        if repo.count_working(conversation_id=context.conversation_id) >= conversation_cap:
            return False
        return repo.count_working(user_id=context.user_id) < user_cap


def tool_outputs(tool: Any, action_name: str, parameters: Dict[str, Any]) -> Tuple[Optional[str], List[dict]]:
    """The files a finished call produced, read off the tool as the executor does.

    Args:
        tool: The tool instance that ran the call.
        action_name: The action called.
        parameters: The call's resolved parameters.

    Returns:
        ``(artifact_id, artifacts)``.
    """
    artifact_id: Optional[str] = None
    artifacts: List[dict] = []
    get_artifact_id = getattr(tool, "get_artifact_id", None)
    if callable(get_artifact_id):
        try:
            value = get_artifact_id(action_name, **parameters)
            if value is not None:
                artifact_id = str(value).strip() or None
        except Exception:
            logger.exception("background job: reading artifact_id failed")
    get_artifacts = getattr(tool, "get_artifacts", None)
    if callable(get_artifacts):
        try:
            artifacts = [
                {"id": str(a["id"]).strip(), "filename": a.get("filename"), "ref": a.get("ref")}
                for a in (get_artifacts(action_name, **parameters) or [])
                if isinstance(a, dict) and a.get("id")
            ]
        except Exception:
            logger.exception("background job: reading artifacts failed")
    # Images a tool queued for this turn's model can't reach a later one.
    drain = getattr(tool, "drain_native_parts", None)
    if callable(drain):
        try:
            drain()
        except Exception:
            logger.debug("background job: draining native parts failed", exc_info=True)
    return artifact_id, artifacts


def complete_from_tool(
    job_id: str,
    *,
    tool: Any,
    action_name: str,
    parameters: Dict[str, Any],
    value: Any = None,
    error: Optional[BaseException] = None,
    secrets: Optional[Mapping[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Finish a job from the tool call that ran it: shape the result as the executor would.

    Args:
        job_id: The job.
        tool: The tool instance.
        action_name: The action called.
        parameters: The resolved parameters (artifact lookups take them).
        value: The tool's return value.
        error: The exception the call raised, if it raised.
        secrets: The turn's filled link secrets, in memory only, put back in a stored whole result.

    Returns:
        The finished row, or None when the job was already final.
    """
    from docsgpt.agents.tool_executor import (
        bound_result_full,
        result_status,
        sanitize_tool_result,
    )

    if error is not None:
        return finalize(
            job_id,
            status="failed",
            error={"type": type(error).__name__, "message": str(error) or type(error).__name__},
        )
    if secrets:
        from docsgpt.agents.tool_executor import with_json_escapes
        from docsgpt.monitors import secret_refs

        # Every copy the job keeps (its text, the journal, the card) gets the reference, escaped echoes included.
        value = secret_refs.redact(value, with_json_escapes(secrets))
    shape = getattr(tool, "job_result", None)
    if callable(shape):
        # What a job keeps can differ from what the turn would have seen (code_executor drops its banner).
        value = shape(value)
    result = sanitize_tool_result(value)
    artifact_id, artifacts = tool_outputs(tool, action_name, parameters)
    text_value = bound_result_full(result_text(result))
    in_band = result_status(result)
    script_error_of = getattr(tool, "job_script_error", None)
    script_error = script_error_of() if callable(script_error_of) and in_band == "error" else None
    with db_readonly() as conn:
        row = BackgroundJobsRepository(conn).get(job_id)
    if row is not None:
        record_final_progress(row, text_value)
    return finalize(
        job_id,
        status="completed" if in_band == "completed" else "failed",
        result=stored_result(
            text_value, status=in_band, artifacts=artifacts, artifact_id=artifact_id, script_error=script_error
        ),
        whole=result if in_band == "completed" else None,
        secrets=secrets,
    )


def result_text(result: Any) -> str:
    """A tool result as text for the job row: JSON for structured results, as models read them."""
    if isinstance(result, (dict, list)):
        try:
            return json.dumps(result, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return str(result)
    return str(result)


def record_final_progress(job: Dict[str, Any], output: str) -> None:
    """Apply a job's ``progress_regex`` to its final output (the only output a non-detached job has)."""
    from docsgpt.background.watch import progress_from

    progress = progress_from(job.get("watch") if isinstance(job.get("watch"), dict) else None, output)
    if progress is None:
        return
    try:
        with db_session() as conn:
            BackgroundJobsRepository(conn).update_progress(str(job["id"]), progress=progress)
    except Exception:
        logger.exception("background job %s: recording progress failed", job.get("id"))


def finalize(
    job_id: str,
    *,
    status: str,
    result: Optional[dict] = None,
    error: Optional[dict] = None,
    output_tail: Optional[str] = None,
    status_message: Optional[str] = None,
    deliver: bool = True,
    stale_seconds: Optional[int] = None,
    whole: Any = None,
    secrets: Optional[Mapping[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Write a job's final state once, settle its journal row and tool-call entry, and deliver it.

    A job whose cancellation was requested ends ``cancelled`` whatever the
    call returned; its result is kept so check_job can still show it.

    Args:
        job_id: The job.
        status: ``completed``, ``failed``, ``cancelled`` or ``lost``.
        result: The stored result (see ``results.stored_result``).
        error: ``{type, message}`` for a failure.
        output_tail: The last output seen.
        status_message: A short human-readable state.
        deliver: Hand the finished job to delivery (resume the conversation).
        stale_seconds: Finish only if the heartbeat is at least this old.
        whole: The call's whole result, stored behind a ref for its conversation when too long to show.
        secrets: The turn's filled link secrets (in memory only), put back in that stored result.

    Returns:
        The finished row, or None when another path finished it first.
    """
    pool.release(job_id)
    result, output_tail = _guard_final(job_id, result, output_tail, whole, secrets)
    try:
        with db_session() as conn:
            repo = BackgroundJobsRepository(conn)
            row = repo.finish(
                job_id,
                status=status,
                result=result,
                error=error,
                output_tail=output_tail,
                status_message=status_message,
                retention_days=int(settings.BACKGROUND_RESULT_RETENTION_DAYS),
                stale_seconds=stale_seconds,
            )
            if row is None:
                return None
            _settle_journal(conn, row)
            patch_origin_entry(conn, row)
    except Exception:
        logger.exception("background job %s: final write failed", job_id)
        return None
    publish_job_updated(row)
    if deliver:
        _deliver(row)
    return row


def _guard_final(
    job_id: str,
    result: Optional[dict],
    output_tail: Optional[str],
    whole: Any = None,
    secrets: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[dict], Optional[str]]:
    """Run the agent's tool-result guardrails on what a finishing job keeps, before it is stored.

    The stored result is what every later reader gets (the continuation turn,
    a fold into the user's next message, ``check_job``, the job card), so it
    is scanned once, here, as a foreground result is scanned before it fans
    out. A job that is no longer running is left alone: the write below
    finds nothing to finish. A job row that still cannot be read after a
    retry names no agent whose controls apply, so its texts are withheld
    rather than stored raw, unless ``GUARDRAILS_ENABLED`` is off. With it off
    the row is read only for a whole result, which ``_guard_whole`` may store.

    Args:
        job_id: The job.
        result: The result about to be stored (``text`` is scanned).
        output_tail: The last output about to be stored.
        whole: The call's whole result; scanned in place of ``text`` when it is stored behind a ref.
        secrets: The turn's filled link secrets, put back in that stored result.

    Returns:
        ``(result, output_tail)`` as they may be stored.
    """
    text_value = result.get("text") if isinstance(result, dict) else None
    if not (isinstance(text_value, str) and text_value) and not output_tail:
        return result, output_tail
    if not settings.GUARDRAILS_ENABLED and (whole is None or not isinstance(result, dict)):
        # Nothing to scan and nothing to store whole: the row would not change a thing.
        return result, output_tail
    from docsgpt.background.guard import guard_job_texts, read_retried, withheld

    def read_job() -> Optional[Dict[str, Any]]:
        with db_readonly() as conn:
            return BackgroundJobsRepository(conn).get(job_id)

    try:
        job = read_retried(read_job, f"background job {job_id}")
    except Exception:
        logger.exception("background job %s: reading the job for its guardrail scan failed", job_id)
        if not settings.GUARDRAILS_ENABLED:
            return result, output_tail
        guarded_text, guarded_tail = withheld(text_value, output_tail)
    else:
        if job is None or job.get("status") != "working":
            return result, output_tail
        # Scanned as it would be stored: an MCP block's JSON text decoded, filled secrets put back.
        whole_text = result_text(_decoded(whole, secrets)) if whole is not None and isinstance(result, dict) else None
        if whole_text is not None and _stores_whole(job, whole_text):
            return _guard_whole(job, result, whole, whole_text, output_tail, secrets)
        guarded_text, guarded_tail = guard_job_texts(job, text_value, output_tail)
    if guarded_text != text_value:
        # A result the guardrails changed is not offered for a re-run.
        result = {**{k: v for k, v in result.items() if k != "script_error"}, "text": guarded_text}
    return result, guarded_tail


def _decoded(whole: Any, secrets: Optional[Mapping[str, str]]) -> Any:
    """A job's whole result as ``offload_job_result`` stores it, so the guardrails scan what a ref would hold."""
    from docsgpt.agents.tool_result_refs import stored_value

    value = stored_value(whole)
    if not secrets:
        return value
    from docsgpt.monitors import secret_refs

    return secret_refs.redact(value, dict(secrets))


def _stores_whole(job: Dict[str, Any], text: str) -> bool:
    """Whether a job's result is too long for the turn that reads it and can be stored for its conversation."""
    from docsgpt.agents import tool_result_refs

    # Over the stored-result cap it would be cut anyway; no point scanning it whole first.
    return (
        tool_result_refs.enabled()
        and bool(job.get("conversation_id"))
        and bool(job.get("user_id"))
        and int(settings.AUTO_RESUME_MAX_RESULT_CHARS) < len(text)
        and len(text.encode("utf-8")) <= int(settings.TOOL_RESULT_REF_MAX_BYTES)
    )


def _guard_whole(
    job: Dict[str, Any],
    result: dict,
    whole: Any,
    whole_text: str,
    output_tail: Optional[str],
    secrets: Optional[Mapping[str, str]] = None,
) -> Tuple[dict, Optional[str]]:
    """Scan a long result whole and store it behind a ref when the guardrails leave it as it is."""
    from docsgpt.agents import tool_result_refs
    from docsgpt.background.guard import guard_job_texts

    guarded_text, guarded_tail = guard_job_texts(job, whole_text, output_tail)
    if guarded_text != whole_text:
        # A result the guardrails changed is kept as they left it, not stored, and not offered for a re-run.
        kept = {k: v for k, v in result.items() if k != "script_error"}
        return {**kept, "text": head_tail(guarded_text, STORED_RESULT_MAX_CHARS)}, guarded_tail
    try:
        offloaded = tool_result_refs.offload_job_result(
            whole,
            user=str(job["user_id"]),
            conversation_id=str(job["conversation_id"]),
            tool=str(job.get("action_name") or job.get("tool_name") or ""),
            max_chars=int(settings.AUTO_RESUME_MAX_RESULT_CHARS),
            secrets=secrets,
        )
    except Exception:
        logger.exception("background job %s: storing its whole result failed", job.get("id"))
        offloaded = None
    if offloaded is None:
        return result, guarded_tail
    return {**result, "result_ref": offloaded.ref, "ref_text": offloaded.text}, guarded_tail


def _settle_journal(conn: Any, row: Dict[str, Any]) -> None:
    """Close the ``tool_call_attempts`` row the turn left ``proposed`` when it handed the call off.

    The turn has already finalized, so nothing else will confirm it: a call
    that produced a result goes straight to ``confirmed``, one that raised or
    was lost to ``failed``.
    """
    key = row.get("tool_call_id")
    if not key:
        return
    repo = ToolCallAttemptsRepository(conn)
    result = row.get("result") or {}
    user_id = row.get("user_id")
    if row.get("status") in ("completed", "failed", "cancelled") and isinstance(result, dict) and "text" in result:
        repo.mark_executed(
            key, result.get("text"), message_id=None, artifact_id=result.get("artifact_id"), user_id=user_id
        )
        return
    error = row.get("error") or {}
    message = error.get("message") if isinstance(error, dict) else None
    if row.get("status") == "lost":
        message = message or LOST_NOTE
    repo.mark_failed(key, f"background job {row.get('status')}: {message or 'no result'}", user_id=user_id)


def patch_origin_entry(conn: Any, row: Dict[str, Any]) -> None:
    """Show the outcome on the turn's tool-call entry, so a reload stops showing it as running."""
    message_id = row.get("origin_message_id")
    if not message_id:
        return
    result = row.get("result") or {}
    in_band = result.get("status") if isinstance(result, dict) else None
    patch: Dict[str, Any] = {
        "status": "completed" if row.get("status") == "completed" and in_band != "error" else "error",
        "job_status": row.get("status"),
        # So a reload still says why (a device's pid, dropped output) without fetching the job.
        "job_notices": job_notices(row),
    }
    # So a reload shows how long it ran without fetching the job.
    for key in ("started_at", "finished_at"):
        value = row.get(key)
        if value is not None:
            patch[f"job_{key}"] = value.isoformat() if hasattr(value, "isoformat") else str(value)
    if isinstance(result, dict):
        if result.get("result_ref"):
            # A later turn of the conversation keeps query_tool_result for it (``history_has_refs``).
            patch["result_ref"] = result["result_ref"]
        if result.get("artifacts"):
            patch["artifacts"] = result["artifacts"]
        if result.get("artifact_id"):
            patch["artifact_id"] = result["artifact_id"]
    ConversationsRepository(conn).patch_tool_call(str(message_id), str(row["id"]), patch)


def _deliver(row: Dict[str, Any]) -> None:
    """Hand a finished job to delivery; a failure here leaves it for the reconciler's sweep."""
    from docsgpt.background.wake import on_job_finished

    try:
        on_job_finished(row)
    except Exception:
        logger.exception("background job %s: delivery failed; the sweep retries it", row.get("id"))

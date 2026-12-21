"""The tool-result guardrail for what reaches a model after its turn ended.

A foreground tool result passes ``ToolExecutor._guardrail_tool_result``
before it fans out to the model, the UI and the journal. Background work
reaches a model later, from another thread or process, with no executor
around: a job's final result (the pool thread, the Celery runner and the
sandbox poller all finish through ``jobs.finalize``), and the data a wake
carries (a watch match, a monitor's page or tool output, a webhook body, an
approver's comment). This module runs the same ``tool_result`` stage on
those, with the engine of the agent that will read them, and reduces the
verdict the same way: a block replaces the text with the shared
"withheld" note, a redaction keeps the scrubbed text.

The engine is rebuilt here from the agent row (its ``config.guardrails``
merged with the instance floor), the way a turn of that agent builds it, and
its decisions are recorded against the message the data belongs to. As in
the foreground, a control that raises during the scan lets the text through
and logs. With ``GUARDRAILS_ENABLED`` off no row is read and nothing is
scanned. The agent row is read again after a short pause when the read
fails, so a database hiccup does not cost a job its result; an engine that
still cannot be built for a job's texts or a wake's data withholds them (each
becomes the "withheld" note) and logs: a failed build cannot tell whether the
agent has controls at all, and a foreground turn fails there.

A judge check calls a model. It bills the payer of the run the data belongs
to: the run in progress when it set one, else the person the data belongs to,
and for data of a team agent's outside traffic (owned by the team's
principal) whoever pays for that agent's published access.
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import nullcontext
from typing import Any, Callable, ContextManager, Dict, Optional, Tuple, TypeVar

from sqlalchemy import text as sql_text

from docsgpt.core.settings import settings
from docsgpt.guardrails.types import TOOL_RESULT_BLOCKED_NOTE, Stage, resolve_tool_result
from docsgpt.quotas.payer import billed_to, current_run_billing, published_access_payer
from docsgpt.workspaces.principal import is_principal_id

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

#: Tries at a read the scan needs before its failure stands.
READ_ATTEMPTS = 3
#: Seconds before the second try; each later try waits this much longer.
READ_BACKOFF_SECONDS = 0.2


def read_retried(read: Callable[[], _T], what: str) -> _T:
    """``read()``, tried again after a short pause when it raises, so a database hiccup does not decide the scan.

    Args:
        read: The read.
        what: What it reads, for the log.

    Returns:
        What ``read`` returned; the last try's exception propagates.
    """
    attempt = 1
    while True:
        try:
            return read()
        except Exception:
            if attempt >= READ_ATTEMPTS:
                raise
            logger.warning("reading %s for a guardrail scan failed (try %d of %d)", what, attempt, READ_ATTEMPTS)
            time.sleep(READ_BACKOFF_SECONDS * attempt)
            attempt += 1


class _EngineOwner:
    """The agent attributes ``build_engine`` and its judge factory read, for a run with no agent object.

    The judge's model (``model_id``, ``llm_name``, ``api_key``) is resolved on
    first read, which only the judge factory does: an engine whose controls
    call no model never depends on that lookup.
    """

    def __init__(self, *, user_id: str, agent_id: Optional[str], agent_row: Optional[Dict[str, Any]], config: Any):
        self.guardrails_config = config
        self.user = user_id
        self.agent_id = agent_id
        self.user_api_key = (agent_row or {}).get("key")
        self.request_id = None
        self.retrieved_docs: list = []
        self.decoded_token = {"sub": user_id}
        self._agent_row = agent_row
        self._model: Optional[Tuple[str, Optional[str], Optional[str], Any]] = None

    def _resolved(self) -> Tuple[str, Optional[str], Optional[str], Any]:
        """``(model_id, model_user_id, llm_name, api_key)`` of the judge, looked up once."""
        if self._model is None:
            from docsgpt.core.model_utils import (
                get_api_key_for_provider,
                get_default_model_id,
                get_provider_from_model_id,
                validate_model_id,
            )
            from docsgpt.core.settings import settings

            user_id = self.user
            # A judge check calls a model: the agent's default one, as a headless run of this agent would.
            candidate = (self._agent_row or {}).get("default_model_id") or ""
            model_user_id: Optional[str] = None
            if candidate and validate_model_id(candidate, user_id=user_id):
                model_id = candidate
                model_user_id = user_id
            else:
                model_id = get_default_model_id()
            llm_name = (
                get_provider_from_model_id(model_id, user_id=user_id) if model_id else None
            ) or settings.LLM_PROVIDER
            self._model = (model_id, model_user_id, llm_name, get_api_key_for_provider(llm_name))
        return self._model

    @property
    def model_id(self) -> str:
        return self._resolved()[0]

    @property
    def model_user_id(self) -> Optional[str]:
        return self._resolved()[1]

    @property
    def llm_name(self) -> Optional[str]:
        return self._resolved()[2]

    @property
    def api_key(self) -> Any:
        return self._resolved()[3]


def _agent_row(agent_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """The agent's ``config``, ``key``, ``default_model_id`` and who owns and pays for it, or None."""
    if not agent_id:
        return None
    from docsgpt.storage.db.session import db_readonly

    with db_readonly() as conn:
        row = conn.execute(
            sql_text(
                "SELECT config, key, default_model_id, user_id, access_payer_id FROM agents "
                "WHERE id = CAST(:id AS uuid)"
            ),
            {"id": str(agent_id)},
        ).fetchone()
    return dict(row._mapping) if row is not None else None


def conversation_agent(conversation_id: Optional[str]) -> Optional[str]:
    """The agent a conversation runs (the one a continuation turn there uses), or None."""
    if not conversation_id:
        return None
    from docsgpt.storage.db.session import db_readonly

    with db_readonly() as conn:
        row = conn.execute(
            sql_text("SELECT agent_id FROM conversations WHERE id = CAST(:id AS uuid)"),
            {"id": str(conversation_id)},
        ).fetchone()
    return str(row[0]) if row is not None and row[0] is not None else None


def engine_for(
    *, user_id: Optional[str], agent_id: Optional[str], tool_name: str = "", action_name: str = ""
) -> Any:
    """The guardrail engine a turn of this agent runs with, or None when no control applies to the data.

    Args:
        user_id: Who the run belongs to.
        agent_id: The agent, or None for an agentless chat (the instance floor still applies).
        tool_name: The tool the data came from, when it came from one.
        action_name: Its action.

    Returns:
        A ``GuardrailEngine`` with a ``tool_result`` stage or, for a search
        tool's result, a local retrieval control that blocks or redacts; else None.
    """
    if not settings.GUARDRAILS_ENABLED:
        return None
    from docsgpt.agents.tool_executor import search_result_controls
    from docsgpt.guardrails.runtime import resolve_config

    row = read_retried(lambda: _agent_row(agent_id), "the agent row")
    config = resolve_config((row or {}).get("config") or {})
    if not config.enabled or not (
        config.has_any(Stage.TOOL_RESULT) or search_result_controls(config, tool_name, action_name)
    ):
        return None
    return engine_for_row(row, config, user_id=user_id, agent_id=agent_id)


def engine_for_row(
    row: Optional[Dict[str, Any]], config: Any, *, user_id: Optional[str], agent_id: Optional[str]
) -> Any:
    """The guardrail engine a turn of the agent in ``row`` runs with, for work done with no agent object.

    Args:
        row: The agent row (``config``, ``key``, ``default_model_id``,
            ``user_id``, ``access_payer_id``), or None for an agentless run.
        config: Its resolved guardrails (``runtime.resolve_config``: its own
            merged with the instance floor).
        user_id: Who the work runs as.
        agent_id: The agent.

    Returns:
        A ``GuardrailEngine`` whose judge bills :func:`_judge_payer` (as
        ``judge_payer``), or None when no control is active.
    """
    from docsgpt.guardrails.runtime import build_engine

    owner = _EngineOwner(user_id=str(user_id or ""), agent_id=agent_id, agent_row=row, config=config)
    engine = build_engine(owner)
    if engine is None:
        return None
    payer = _judge_payer(user_id, row)
    if payer:
        try:
            engine.judge_payer = payer
        except AttributeError:
            logger.warning("guardrail engine takes no payer; its judge bills %s", user_id)
    return engine


def judge_billing(engine: Any) -> ContextManager[Any]:
    """The billing a check's model call runs under: the engine's ``judge_payer``, else the run's own."""
    payer = getattr(engine, "judge_payer", None)
    return billed_to(payer) if isinstance(payer, str) and payer else nullcontext()


def _judge_payer(user_id: Optional[str], row: Optional[Dict[str, Any]]) -> Optional[str]:
    """Who the judge bills when the run in progress names no payer, or None to bill ``user_id`` itself.

    Args:
        user_id: Who the data belongs to.
        row: The agent row from :func:`_agent_row`.

    Returns:
        The published-access payer when ``user_id`` is a team principal, else None.
    """
    billing = current_run_billing()
    if billing is not None and billing.payer:
        return billing.payer
    if is_principal_id(user_id):
        return published_access_payer(row or {})
    return None


def scan(
    engine: Any,
    value: str,
    *,
    tool_name: str,
    action_name: str,
    message_id: Optional[str] = None,
) -> str:
    """Run the ``tool_result`` stage on ``value`` and return what the model may read.

    Mirrors ``ToolExecutor._guardrail_tool_result``, a search tool's result
    screened first by the retrieval stage's local block and redact controls
    (``screen_search_result``), then records the decision against
    ``message_id`` (the turn that started the work).

    Args:
        engine: From :func:`engine_for`; None lets ``value`` through.
        value: The text.
        tool_name: The tool the text came from (the scan context).
        action_name: Its action.
        message_id: The message the decision is recorded against.

    Returns:
        ``value``, the scrubbed text, or the withheld note.
    """
    if engine is None or not isinstance(value, str) or not value:
        return value
    from docsgpt.agents.tool_executor import screen_search_result

    billing = judge_billing(engine)
    try:
        engine.context.tool_name = tool_name
        engine.context.action_name = action_name
        with billing:
            value = screen_search_result(engine, value, tool_name, action_name)
            decision = engine.evaluate(value, Stage.TOOL_RESULT)
    except Exception:
        logger.exception("Background tool-result guardrail failed for %s.%s", tool_name, action_name)
        return value
    recorder = getattr(engine, "recorder", None)
    if recorder is not None and hasattr(recorder, "flush"):
        try:
            recorder.flush(message_id)
        except Exception:
            logger.exception("Recording a background guardrail decision failed")
    return resolve_tool_result(value, decision)


def guard_job_texts(job: Dict[str, Any], *values: Optional[str]) -> Tuple[Optional[str], ...]:
    """A finished job's texts (its result, its last output) as the model, the UI and the journal may see them.

    Args:
        job: The ``background_jobs`` row (``user_id``, ``agent_id``, tool, origin message).
        *values: The texts; None and empty ones pass through.

    Returns:
        The texts after the agent's ``tool_result`` guardrails, in order;
        each non-empty one becomes the withheld note when the engine cannot be built.
    """
    if not any(isinstance(v, str) and v for v in values):
        return values
    try:
        engine = engine_for(
            user_id=job.get("user_id"),
            agent_id=job.get("agent_id"),
            tool_name=str(job.get("tool_name") or ""),
            action_name=str(job.get("action_name") or ""),
        )
    except Exception:
        logger.exception("background job %s: building the guardrail engine failed", job.get("id"))
        return withheld(*values)
    message_id = str(job["origin_message_id"]) if job.get("origin_message_id") else None
    return tuple(
        scan(
            engine,
            value,
            tool_name=str(job.get("tool_name") or ""),
            action_name=str(job.get("action_name") or ""),
            message_id=message_id,
        )
        if isinstance(value, str)
        else value
        for value in values
    )


def withheld(*values: Optional[str]) -> Tuple[Optional[str], ...]:
    """``values`` with each non-empty text replaced by the withheld note, for texts no scan could screen.

    Args:
        *values: The texts; None and empty ones are kept.

    Returns:
        The texts, in order.
    """
    return tuple(TOOL_RESULT_BLOCKED_NOTE if isinstance(v, str) and v else v for v in values)


def guard_payload(
    *,
    user_id: str,
    conversation_id: str,
    source: str,
    payload: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """A wake's untrusted data after the ``tool_result`` guardrails of the agent that will read it.

    The payload is scanned once, as the JSON the model is shown. A redaction
    keeps the payload's shape when the scrubbed JSON still parses, else the
    payload becomes ``{"data": <scrubbed text>}``; a block replaces it with
    ``{"withheld": <note>}``. So does a scan that cannot be prepared (the
    conversation's agent can't be read, or its engine can't be built), as a
    job's texts are withheld then: a failed build cannot tell whether the agent
    has controls at all.

    Args:
        user_id: The conversation's owner.
        conversation_id: The conversation the continuation runs in.
        source: The wake source (the scan's action name).
        payload: The data, or None.

    Returns:
        The payload to queue.
    """
    if not payload or not settings.GUARDRAILS_ENABLED:
        return payload
    try:
        rendered = json.dumps(payload, ensure_ascii=False, default=str)
        agent_id = read_retried(lambda: conversation_agent(conversation_id), "the conversation's agent")
        engine = engine_for(user_id=user_id, agent_id=agent_id)
    except Exception:
        logger.exception("wake: preparing the guardrail scan failed (%s)", conversation_id)
        return {"withheld": TOOL_RESULT_BLOCKED_NOTE}
    if engine is None:
        return payload
    guarded = scan(engine, rendered, tool_name="background_event", action_name=source)
    if guarded == rendered:
        return payload
    if guarded == TOOL_RESULT_BLOCKED_NOTE:
        return {"withheld": guarded}
    try:
        reparsed = json.loads(guarded)
    except (TypeError, ValueError):
        return {"data": guarded}
    return reparsed if isinstance(reparsed, dict) else {"data": guarded}

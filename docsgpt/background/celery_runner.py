"""The ``celery`` runner: an explicit ``background=true`` call run entirely in a worker.

The turn writes the job and queues it; the worker rebuilds the caller's
``ToolExecutor`` (same user, agent, caller rules and connections), resolves
the tool by its row id, runs the call and finishes the job. The call was
already approved, if it needed approval, before it got here. A model call
inside it (a tool that asks one, the guardrail judge) bills the turn's payer,
not the identity the executor is rebuilt as.

At most once: the task is never retried or redelivered, because a tool call
may have side effects. A worker that dies mid-call leaves the job's heartbeat
to go stale, and the sweep reports it lost with the verify-before-retrying
note.
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from typing import Any, ContextManager, Dict, Optional, Tuple

from docsgpt.background import jobs, pool
from docsgpt.quotas.payer import RUN_KINDS, billed_to, current_run_billing, payer_for
from docsgpt.quotas.run_limits import RunLimits
from docsgpt.quotas.service import NoPayerError
from docsgpt.storage.db.repositories.background_jobs import BackgroundJobsRepository
from docsgpt.storage.db.session import db_readonly, db_session

logger = logging.getLogger(__name__)


def worker_payload(executor: Any, tool_data: Dict[str, Any], action_name: str, arguments: Any) -> Dict[str, Any]:
    """What a worker needs to rebuild a call: the caller's identity and the call itself.

    The agent API key travels in the task message only, never on the job row.

    Args:
        executor: The turn's ``ToolExecutor``.
        tool_data: The tool row being called.
        action_name: The action.
        arguments: The model's arguments, without ``background`` / ``watch``.

    Returns:
        A JSON-safe dict. ``payer``, ``run_kind`` and ``team_id`` are the
        turn's billing (``billed_to``; every chat and run opens one), each None
        when the turn set none: the identity then pays. ``workspace_team_id``
        is the chat's workspace, whose tools the worker offers. ``reader`` is
        who reads the turn's answers (``resource_access.current_run_reader``),
        so the worker leaves out the team items they can't use, as the turn
        does.
    """
    # Lazy: docsgpt.api's package import pulls in every route module.
    from docsgpt.api.user.resource_access import current_run_reader

    billing = current_run_billing()
    return {
        "user": executor.user,
        "reader": current_run_reader(),
        "payer": billing.payer if billing is not None and billing.payer else None,
        "run_kind": billing.kind if billing is not None else None,
        "team_id": billing.team_id if billing is not None else None,
        "user_api_key": executor.user_api_key,
        "agent_id": str(executor.agent_id) if executor.agent_id else None,
        "external_caller": bool(executor.external_caller),
        "public_link_caller": bool(executor.public_link_caller),
        "api_write_allowlist": sorted(executor.api_write_allowlist or []),
        "conversation_id": executor.conversation_id,
        "message_id": executor.message_id,
        "model_id": getattr(executor, "model_id", None),
        # The chat's workspace, whose tools the call is looked up among.
        "workspace_team_id": getattr(executor, "workspace_team_id", None),
        "tool_row_id": str(tool_data.get("id")) if tool_data.get("id") else None,
        "tool_name": tool_data.get("name"),
        "action_name": action_name,
        "arguments": arguments if isinstance(arguments, dict) else {},
    }


def enqueue(job_id: str, payload: Dict[str, Any]) -> bool:
    """Queue a job for a worker; on failure the job is failed quietly and the call runs in this process.

    Returns:
        True when queued.
    """
    try:
        from docsgpt.api.user.tasks import run_background_tool_call

        run_background_tool_call.apply_async(args=[job_id, payload])
        return True
    except Exception as exc:
        logger.exception("background job %s: queueing it failed; the call runs in this process instead", job_id)
        jobs.finalize(
            job_id,
            status="failed",
            error={"type": type(exc).__name__, "message": "the job could not be queued"},
            deliver=False,
        )
        with db_session() as conn:
            BackgroundJobsRepository(conn).claim_delivery(job_id, "suppressed")
        return False


def _resolve_tool(executor: Any, payload: Dict[str, Any]) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Find the called tool among the caller's tools by row id (user tools are keyed by position)."""
    row_id = payload.get("tool_row_id")
    for key, tool_data in executor.get_tools().items():
        if row_id and str(tool_data.get("id")) == row_id:
            return key, tool_data
    return None


def run_job(job_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Run a queued background call in this worker and finish its job, billed to the turn's payer.

    The executor is rebuilt as the turn's identity (for a team agent reached
    by its key, the team's principal), so the payer travels separately: the
    payload's ``payer``, or for a job queued without one, whoever pays for the
    agent's published access when the identity is a principal. The job's
    usage keeps the turn's run kind and workspace, and its model calls are
    checked against the payer's allowance and the agent's limit, as the
    turn's were.

    Args:
        job_id: The job.
        payload: From :func:`worker_payload`.

    Returns:
        A summary for the task result.
    """
    payer = payload.get("payer")
    if not payer:
        try:
            payer = payer_for(payload.get("user"), payload.get("agent_id"))
        except Exception:
            logger.exception("background job %s: reading its payer failed", job_id)
            payer = None
    kind = payload.get("run_kind")
    team_id = payload.get("team_id")
    agent_id, api_key = payload.get("agent_id"), payload.get("user_api_key")
    try:
        limits = RunLimits.start(
            payer,
            bucket="agent" if agent_id or api_key else "direct",
            agent_id=agent_id,
            api_key=api_key,
            outside=kind == "published",
        )
    except NoPayerError as exc:
        # A team principal is never a payer: the call never starts, so nothing is spent.
        logger.error("background job %s: its payer is a team principal; the call is refused", job_id)
        jobs.finalize(job_id, status="failed", error={"type": "NoPayerError", "message": exc.message})
        return {"state": "no_payer"}
    billing = billed_to(
        payer,
        # A payload from an older worker may carry neither; an unknown kind is dropped, not fatal.
        kind=kind if kind in RUN_KINDS else None,
        team_id=team_id if isinstance(team_id, str) else None,
        limits=limits,
    )
    with billing, _read_as(payload):
        return _run_job(job_id, payload)


def _read_as(payload: Dict[str, Any]) -> ContextManager[None]:
    """The turn's reader around the worker's call, so a team item they can't use stays out, as in the turn.

    A payload queued before the reader travelled with it: an agent's job reads
    as an outside caller nobody signed in as, which leaves out any other team's
    item (the call then fails as no longer available rather than run for
    someone who may have lost it); an agentless job has no holder refs to judge.

    Args:
        payload: From :func:`worker_payload`.

    Returns:
        The context to run the call in.
    """
    from docsgpt.api.user.resource_access import run_reader

    if "reader" in payload:
        reader = payload["reader"]
    else:
        reader = "" if payload.get("agent_id") else None
    # None: the turn ran outside any run's reader, so nothing was left out there either.
    return run_reader(reader) if reader is not None else nullcontext()


def _run_job(job_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """The body of :func:`run_job`."""
    from celery.exceptions import SoftTimeLimitExceeded

    from docsgpt.agents.tool_executor import ToolExecutor, api_tool_action_with_secrets
    from docsgpt.agents.tool_pins import resolve_arguments

    with db_readonly() as conn:
        row = BackgroundJobsRepository(conn).get(job_id)
    if row is None or row.get("status") != "working":
        return {"state": "gone"}
    if row.get("cancel_requested_at"):
        jobs.finalize(job_id, status="cancelled", status_message="cancelled before it started")
        return {"state": "cancelled"}
    with db_session() as conn:
        if not BackgroundJobsRepository(conn).set_runner(job_id, runner="celery", lease_owner=pool.lease_owner()):
            return {"state": "gone"}
    pool.hold(job_id)

    action_name = payload.get("action_name") or row.get("action_name")
    tool = None
    parameters: Dict[str, Any] = {}
    try:
        executor = ToolExecutor(
            user_api_key=payload.get("user_api_key"),
            user=payload.get("user"),
            decoded_token={"sub": payload.get("user")},
            agent_id=payload.get("agent_id"),
            external_caller=bool(payload.get("external_caller")),
            public_link_caller=bool(payload.get("public_link_caller")),
            api_write_allowlist=payload.get("api_write_allowlist") or [],
        )
        executor.conversation_id = payload.get("conversation_id")
        executor.message_id = payload.get("message_id")
        executor.model_id = payload.get("model_id")
        executor.workspace_team_id = payload.get("workspace_team_id") or None
        found = _resolve_tool(executor, payload)
        if found is None:
            raise LookupError(f"the tool {payload.get('tool_name')!r} is no longer available")
        tool_key, tool_data = found
        if tool_data["name"] == "api_tool":
            action_data = api_tool_action_with_secrets(tool_data, action_name, executor.user)
        else:
            action_data = next(a for a in tool_data["actions"] if a["name"] == action_name)
        sections = resolve_arguments(
            action_data, payload.get("arguments") or {}, executor._connection_parameters(tool_data)
        )
        parameters = sections["parameters"]
        tool = executor._get_or_load_tool(
            tool_data,
            tool_key,
            action_name,
            headers=sections["headers"],
            query_params=sections["query_params"],
        )
        if tool is None:
            raise LookupError(f"the tool {payload.get('tool_name')!r} could not be loaded")
        kwargs = sections["body"] if tool_data["name"] == "api_tool" else parameters
        value = tool.execute_action(action_name, **kwargs)
    except SoftTimeLimitExceeded:
        jobs.finalize(
            job_id,
            status="failed",
            error={"type": "TimeoutError", "message": "The job ran past its time limit and was stopped."},
        )
        return {"state": "timeout"}
    except Exception as exc:
        logger.exception("background job %s: the call failed in the worker", job_id)
        jobs.complete_from_tool(job_id, tool=tool, action_name=action_name, parameters=parameters, error=exc)
        return {"state": "failed"}
    done = jobs.complete_from_tool(job_id, tool=tool, action_name=action_name, parameters=parameters, value=value)
    return {"state": "finished", "status": (done or {}).get("status")}

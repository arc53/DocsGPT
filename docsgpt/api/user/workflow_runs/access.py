"""Who may read a workflow run, shared by the Flask routes and the download route.

A run is the caller's when they started it (``workflow_runs.user_id``). It
belongs to the agent that ran it (``inputs.agent_id``), so a personal access
token restricted to some agents reaches only those agents' runs; a run
without an agent (the builder preview) is outside every such allowlist.
A run of a team's workflow is the team's as well: someone who left the team
can't read it, as with their chats there, and can again if re-added. A run of
a team's workflow agent shared into another team reads for a member of that
team while the share is live, as the agent itself does.
Everything else reads as not found, so a token learns nothing about runs it
may not see.
"""

from __future__ import annotations

import uuid
from typing import Any, Iterable, Optional

from sqlalchemy import text

from docsgpt.api.pat.rules import missing_scope_response
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.workflow_runs import WorkflowRunsRepository
from docsgpt.workspaces.principal import is_principal_id, team_of_principal
from docsgpt.workspaces.roles import team_role_for

# Resource families a run route can hold a token to: only agents. A token
# restricted on anything else is refused, since a run can read sources, tools
# and prompts this check cannot see.
RUN_RESTRICTABLE_FAMILIES = ("agents",)


def canonical_id(value: object) -> str:
    """A UUID in its canonical lower-case form; other values as text."""
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return str(value)


def run_agent_id(run: dict) -> Optional[str]:
    """The agent that ran ``run``, or None for a run without one."""
    inputs = run.get("inputs")
    agent_id = inputs.get("agent_id") if isinstance(inputs, dict) else None
    return canonical_id(agent_id) if agent_id else None


def agent_allowed(run: dict, allowed_agents: Optional[Iterable[str]]) -> bool:
    """Whether a run passes an agent allowlist (``None`` means no allowlist)."""
    if allowed_agents is None:
        return True
    agent_id = run_agent_id(run)
    return agent_id is not None and agent_id in {canonical_id(a) for a in allowed_agents}


def run_in_reach(conn, run: dict, user_id: Optional[str]) -> bool:
    """Whether ``user_id`` may still reach the team workflow ``run`` ran, when a team's.

    Only says whether the team side lets the caller in; whose run it is gets checked by the caller.

    Args:
        conn: A database connection.
        run: The run row (needs ``workflow_id``; ``inputs.agent_id`` for a run through an agent).
        user_id: The caller.

    Returns:
        For a run of a team's workflow: True when the caller is in that team, or may use the
        workflow's agent the run went through by a live share into a team they are in. True for
        any other run.
    """
    workflow_id = run.get("workflow_id")
    if not workflow_id:
        return True
    owner = conn.execute(
        text("SELECT user_id FROM workflows WHERE id = CAST(:id AS uuid)"), {"id": str(workflow_id)}
    ).scalar()
    if not is_principal_id(owner):
        return True
    if team_role_for(conn, user_id, team_of_principal(owner)) is not None:
        return True
    return _shared_agent_in_reach(conn, run, str(workflow_id), user_id)


def _shared_agent_in_reach(conn, run: dict, workflow_id: str, user_id: Optional[str]) -> bool:
    """Whether the run went through this workflow's agent and the caller may use it through a share.

    The agent must be the workflow's own, so a run can't borrow another agent's share.

    Args:
        conn: A database connection.
        run: The run row.
        workflow_id: The run's workflow.
        user_id: The caller.

    Returns:
        True when the caller can use that agent now (a live share into a team they are in).
    """
    agent_id = run_agent_id(run)
    if not user_id or not agent_id:
        return False
    agent_workflow = conn.execute(
        text("SELECT workflow_id FROM agents WHERE id = CAST(:id AS uuid)"), {"id": agent_id}
    ).scalar()
    if agent_workflow is None or canonical_id(agent_workflow) != canonical_id(workflow_id):
        return False
    # Imported here: the access module loads the agent and workflow APIs.
    from docsgpt.api.user.resource_access import resolve

    access = resolve(conn, "agent", agent_id, user_id)
    return access is not None and access.can("use")


def holds_error_detail(steps: Any) -> bool:
    """Whether saved run steps carry a failed step prompt's ``error_detail`` anywhere.

    Args:
        steps: A run's saved steps: step entries, each possibly with loop ``items`` and their ``steps``.

    Returns:
        True when a step, a loop item or a step inside an item holds one.
    """
    for step in steps if isinstance(steps, list) else ():
        if not isinstance(step, dict):
            continue
        if step.get("error_detail") is not None:
            return True
        for item in step.get("items") or ():
            if isinstance(item, dict) and (
                item.get("error_detail") is not None or holds_error_detail(item.get("steps"))
            ):
                return True
    return False


def without_error_detail(steps: Any) -> Any:
    """Saved run steps with every ``error_detail`` left out, in loop items and their steps too.

    Args:
        steps: A run's saved steps; anything else is returned as it is.

    Returns:
        A copy of the steps, the rest of each entry unchanged.
    """
    if not isinstance(steps, list):
        return steps
    out = []
    for step in steps:
        if isinstance(step, dict):
            step = {key: value for key, value in step.items() if key != "error_detail"}
            if isinstance(step.get("items"), list):
                step["items"] = [
                    {
                        **{key: value for key, value in item.items() if key != "error_detail"},
                        "steps": without_error_detail(item.get("steps")),
                    }
                    if isinstance(item, dict)
                    else item
                    for item in step["items"]
                ]
        out.append(step)
    return out


def may_read_error_detail(conn, request: Any, workflow_id: Any, user_id: Optional[str]) -> bool:
    """Whether ``user_id`` may read the detail of a run's failed step prompts.

    The detail names a step, a prompt line and a filter or variable of the workflow's own prompt
    source, so it goes to whoever may open that workflow, as ``GET /api/workflows/<id>`` decides:
    the workflow's ``view`` check, and for a personal access token the ``workflows:read`` scope.
    Someone who only reads the run, such as a person who started it through an agent shared with
    them to use, gets the step's public error alone.

    Args:
        conn: A database connection.
        request: The current request (its ``decoded_token`` names a token's scopes).
        workflow_id: The run's workflow; a run without one gets no detail.
        user_id: The reader.

    Returns:
        True when the reader may open the workflow.
    """
    if not workflow_id or not user_id or missing_scope_response(request, "workflows:read") is not None:
        return False
    # Imported here, as in _shared_agent_in_reach: the access module loads the workflow API only when asked.
    from docsgpt.api.user.resource_access import AccessDenied
    from docsgpt.api.user.workflows.routes import _workflow_access

    try:
        _workflow_access(conn, str(workflow_id), user_id, "view")
    except AccessDenied:
        return False
    return True


def visible_run(conn, run_id: str, user_id: Optional[str], allowed_agents: Optional[Iterable[str]]) -> Optional[dict]:
    """The run when the caller may read it, else None.

    Args:
        conn: A database connection.
        run_id: The run's id, as the client sent it.
        user_id: The caller.
        allowed_agents: The caller's agent allowlist, or None when unrestricted.

    Returns:
        The run row, or None when it is missing, someone else's, outside
        the allowlist, or a run of a team's workflow the caller no longer reaches.
    """
    if not user_id or not looks_like_uuid(run_id):
        return None
    run = WorkflowRunsRepository(conn).get(run_id)
    if run is None or run.get("user_id") != user_id or not agent_allowed(run, allowed_agents):
        return None
    if not run_in_reach(conn, run, user_id):
        return None
    return run

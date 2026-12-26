"""Which Memory tool an agent writes to, and what its memory switches do to it."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from sqlalchemy import Connection

from docsgpt.guardrails.config import MemoryConfig, memory_config_of
from docsgpt.quotas.payer import current_run_billing
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.workspaces.principal import is_principal_id

SEARCH_ACTION = "memory_search"

#: The switch each trigger of an update obeys.
TRIGGER_SWITCHES = {"turn": "update_after_conversation", "compression": "save_before_compression"}


@dataclass(frozen=True)
class MemoryScope:
    """Whose memory an update writes, and who pays for it; fixed when its text is captured.

    Attributes:
        user_id: The person (or team principal) the run executes as, as the Memory tool itself is scoped.
        agent_id: The agent.
        payer_id: Who the run bills.
        run_kind: What the run is.
        team_id: The team workspace of the run.
    """

    user_id: str
    agent_id: str
    payer_id: Optional[str] = None
    run_kind: Optional[str] = None
    team_id: Optional[str] = None


def run_scope(
    *, user_id: Any, agent_id: Any, external_caller: bool = False, public_link_caller: bool = False,
    headless: bool = False,
) -> Optional[MemoryScope]:
    """The scope of the run in progress, or None when it must not write memories by itself.

    A run of a published agent (an API key, a widget, a public link, a
    webhook) never does: all but the public link run as the agent's owner, so
    what one visitor says would be remembered for the owner and every other
    visitor. Nor does a chat without a saved agent, which has no switches, or
    a run that is not a person's chat (a scheduled run, for one). The turn a
    background job adds to a chat runs as the agent's owner whoever's chat it
    is, so it does only in the owner's own: the chat's person is its payer.

    Args:
        user_id: Whom the run executes as.
        agent_id: The agent it runs.
        external_caller: The caller came through the API or a widget.
        public_link_caller: The caller came through a public link.
        headless: Nobody is at the other end: a run in the background.

    Returns:
        The scope, with the billing of the run in progress.
    """
    if not isinstance(user_id, str) or not user_id or not looks_like_uuid(str(agent_id or "")):
        return None
    billing = current_run_billing()
    kind = billing.kind if billing is not None else None
    if external_caller or public_link_caller or kind not in (None, "chat"):
        return None
    payer = billing.payer if billing is not None else None
    if headless and (kind != "chat" or payer != user_id):
        return None
    if not payer and not is_principal_id(user_id):
        payer = user_id
    return MemoryScope(
        user_id=user_id,
        agent_id=str(agent_id),
        payer_id=payer,
        run_kind=kind,
        team_id=billing.team_id if billing is not None else None,
    )


def agent_memory_config(agent: Any) -> MemoryConfig:
    """The memory switches of a running agent; everything automatic off for one that carries none."""
    config = getattr(agent, "memory_config", None)
    return config if isinstance(config, MemoryConfig) else MemoryConfig()


def writable_tool_ids(conn: Connection, agent_id: str, trigger: str) -> List[str]:
    """The Memory tools an agent may write to by itself, while the trigger's switch is on.

    Resolved as a run resolves the agent's tools, so a tool that was
    detached, deleted or revoked is not among them. An update writes to the
    first.

    Args:
        conn: Open database connection.
        agent_id: The agent.
        trigger: ``turn`` or ``compression``.

    Returns:
        The tools' ids in the agent's order; none when the switch is off.
    """
    # Lazy: docsgpt.api's package import pulls in every route module.
    from docsgpt.api.user.resource_access import resolve_holder_tools

    agent = AgentsRepository(conn).get_by_id(str(agent_id))
    if not agent or not getattr(memory_config_of(agent.get("config")), TRIGGER_SWITCHES[trigger]):
        return []
    tools = resolve_holder_tools(conn, "agent", agent, agent.get("tools") or [])
    return [tool_id for tool_id, tool in tools.items() if tool.get("name") == "memory"]


def apply_search_setting(tools: Dict[str, Dict], config: Optional[dict]) -> Dict[str, Dict]:
    """An agent's resolved tools, its Memory tools without their search when the agent turned it off.

    The action is no longer offered to the model, and ``search_enabled``
    makes the tool refuse a call that arrives another way: from a paused
    turn's saved tools, a tool script or a prompt template.

    Args:
        tools: The tools a run resolved, by id.
        config: The agent's stored ``config``.

    Returns:
        ``tools``, with changed copies of the Memory tools' rows.
    """
    if memory_config_of(config).search:
        return tools
    return {
        tool_id: _without_search(tool) if isinstance(tool, dict) and tool.get("name") == "memory" else tool
        for tool_id, tool in tools.items()
    }


def _without_search(tool: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of a Memory tool's row with no search action."""
    actions = tool.get("actions")
    return {
        **tool,
        "config": {**(tool.get("config") or {}), "search_enabled": False},
        "actions": [a for a in actions if not (isinstance(a, dict) and a.get("name") == SEARCH_ACTION)]
        if isinstance(actions, list) else actions,
    }

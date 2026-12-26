"""The tool results a prompt template prints as ``{{ tools.<tool>.<action> }}``, read before the run starts."""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, Optional, Set

from docsgpt.agents.tools.action_contracts import is_read_only, needs_input
from docsgpt.agents.tools.tool_manager import ToolManager
from docsgpt.connectors.permissions import PERMISSION_ALWAYS, action_permission
from docsgpt.core.run_budget import is_budget_exhausted
from docsgpt.core.settings import settings
from docsgpt.templates.template_engine import TemplateEngine

logger = logging.getLogger(__name__)


def prompt_tool_values(executor: Any, template: Optional[str], user_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """Run the read-only actions ``template`` names, on the toolset the run gets.

    Rendering a prompt changes nothing and asks nobody, so a write action, one switched off or set to
    ask first, and a tool on a connected account are left out and render empty. A bare ``{{ tools.<tool> }}``
    also leaves out an action that says nothing without an input it has no value for, such as a search with
    no saved query (``needs_input``).

    Args:
        executor: The run's ``ToolExecutor``.
        template: The unrendered prompt.
        user_id: Who the run acts as.

    Returns:
        Results by tool name and tool id, then action name; None when there are none.
    """
    if not settings.ENABLE_TOOL_PREFETCH or not template or "{{" not in template or "}}" not in template:
        return None
    named = TemplateEngine().extract_tool_usages(template)
    if not named.keys() - {"enabled"}:
        return None
    values: Dict[str, Any] = {}
    # Default tools first: a stored tool takes its name over, the last one when there are more.
    tools = _attempt(
        "the run's tools",
        lambda: sorted(executor.get_tools().values(), key=lambda tool: not tool.get("default")),
    )
    for tool in tools or []:
        tool_id = str(tool.get("_id") or tool.get("id"))
        actions = named.get(tool["name"], set()) | named.get(tool_id, set())
        if not actions or tool.get("client_side") or tool.get("connection_id"):
            continue
        results = _attempt(tool["name"], lambda: _read(tool, tool_id, actions, user_id or "local"))
        if results:
            values[tool["name"]] = values[tool_id] = results
    return values or None


def _read(tool: Dict[str, Any], tool_id: str, actions: Set[Optional[str]], user_id: str) -> Dict[str, Any]:
    """The results of one tool's read-only ``actions``, run with their saved arguments.

    None among ``actions`` is the tool named alone: every action, but one that ``needs_input`` only when its
    required parameters all have a value.
    """
    name = tool["name"]
    config = {**(tool.get("config") or {}), "tool_id": tool_id}
    instance = ToolManager(config={}).load_tool(name, config, user_id=user_id)
    stored = {action.get("name"): action for action in tool.get("actions") or []}
    results: Dict[str, Any] = {}
    for action in instance.get_actions_metadata():
        action_name = action["name"]
        # A row saved before the actions were named after their tool holds ``view``, not ``memory_view``.
        saved = stored.get(action_name) or stored.get(action_name.partition("_")[2]) or {}
        if not actions & {None, action_name}:
            continue
        if not is_read_only(name, action) or action_permission(saved) != PERMISSION_ALWAYS:
            continue
        saved_params = (saved.get("parameters") or {}).get("properties") or {}
        parameters = action.get("parameters") or {}
        arguments = {}
        for param, spec in (parameters.get("properties") or {}).items():
            # A tool saved from its form holds "" for every parameter nobody filled in.
            for value in ((saved_params.get(param) or {}).get("value"), config.get(param), spec.get("default")):
                if value not in (None, ""):
                    arguments[param] = value
                    break
        missing = set(parameters.get("required") or ()) - arguments.keys()
        if missing and action_name not in actions and needs_input(name, action):
            continue
        result = _attempt(f"{name}.{action_name}", lambda: instance.execute_action(action_name, **arguments))
        if result is not None:
            results[action_name] = result
    return results


def _attempt(what: str, call: Callable[[], Any]) -> Any:
    """``call()``, or None when it fails; a time limit still ends the run."""
    try:
        return call()
    except Exception as exc:
        if is_budget_exhausted(exc):
            raise
        logger.warning("Prompt value left empty: %s failed with %s", what, type(exc).__name__)
        return None

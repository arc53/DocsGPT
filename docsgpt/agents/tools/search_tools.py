"""Server-side tool that finds the turn's tool actions held back from the model and makes them callable."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from docsgpt.agents.tool_search import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    SEARCH_TOOLS,
    SEARCH_TOOLS_TOOL_ID,
    catalog_of,
)
from docsgpt.agents.tools.action_contracts import contract, scalar
from docsgpt.agents.tools.base import Tool

_DESCRIPTION = (
    "Find tools that are available but not listed here, by what you need to do (a few words, e.g. "
    "'create issue'); the matches become callable right away."
)


def search_tools_action(description: str = _DESCRIPTION) -> Dict[str, Any]:
    """The ``search_tools`` action as the model sees it."""
    return {
        "name": SEARCH_TOOLS,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "What the tool should do, in a few words, or its exact name.",
                },
                "limit": {
                    "type": "integer",
                    "description": f"Most tools to return; {DEFAULT_LIMIT} by default, at most {MAX_LIMIT}.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    }


def add_search_tools_tool(tools_dict: Dict[str, Any], description: str = _DESCRIPTION) -> None:
    """Add the tool to ``tools_dict`` with ``description``, which names the tools it reaches."""
    tools_dict[SEARCH_TOOLS_TOOL_ID] = {
        "id": SEARCH_TOOLS_TOOL_ID,
        "name": SEARCH_TOOLS,
        "actions": [{**search_tools_action(description), "active": True}],
        "config": {},
    }


class SearchToolsTool(Tool):
    """Search Tools

    Ranks the turn's tool actions against a query and makes the matches
    callable for the rest of the turn.
    """

    internal = True
    action_contracts = {
        SEARCH_TOOLS: contract(
            scalar("string", "The matching actions, one per line: name, tool, description, parameters, returns."),
            read_only=True,
        ),
    }

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self.config = config or {}

    def get_actions_metadata(self) -> List[Dict[str, Any]]:
        return [search_tools_action()]

    def get_config_requirements(self) -> Dict[str, Any]:
        return {}

    def execute_action(self, action_name: str, **kwargs: Any) -> Any:
        if action_name != SEARCH_TOOLS:
            return f"Error: unknown action '{action_name}'."
        catalog = catalog_of(self.config.get("executor"))
        if catalog is None or not catalog.searching:
            return "Error: every tool of this turn is already listed; call them directly."
        return catalog.run_search(kwargs.get("query"), kwargs.get("limit"))
